"""Invoice creation workflow mixin."""

from __future__ import annotations

import datetime as dt
import logging
from decimal import Decimal

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app import metrics
from app.core.exceptions import MissingBankDetailsError, SaleOperationConflictError, SuoOpsException
from app.models import models
from app.services.fiscalization_service import VATCalculator
from app.utils.id_generator import generate_id
from app.utils.invoice_delivery import hide_merchant_bank, online_invoice_fee

logger = logging.getLogger(__name__)


class InvoiceCreationMixin:
    """Handles invoice creation and caching concerns."""

    db: Session

    def _find_recent_duplicate(self, issuer_id: int, data: dict) -> models.Invoice | None:
        """Return a just-created identical revenue invoice, if any (idempotency).

        Matches on issuer + amount + customer identity + item descriptions within
        a short window, so an accidental double-submit reuses the first invoice
        instead of spawning a duplicate. Deliberately conservative: a genuine
        re-issue of the exact same invoice can just be created again after the
        window passes.
        """
        try:
            amount = Decimal(str(data.get("amount")))
        except Exception:  # noqa: BLE001
            return None
        # Quick-sale (walk-in) entries intentionally repeat: a shop can sell the
        # same-priced item with the same generic "Walk-in Customer" name and
        # description to several different customers within the same minute.
        # Deduping those would silently merge distinct sales and undercount
        # real business activity, so this guard only applies to named-customer
        # invoices where a repeat really does look like an accidental
        # double-submit.
        # A storefront checkout owns its own delivery selection and escrow code.
        # Matching goods/customer/total does not make two checkouts the same order.
        if data.get("channel") in {"quick_sale", "storefront"}:
            return None
        name = str(data.get("customer_name") or "").strip().lower()
        if not name:
            return None
        phone = str(data.get("customer_phone") or "").strip() or None
        email = str(data.get("customer_email") or "").strip().lower() or None
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)

        want_descs = sorted(
            (str(ld.get("description") or "").strip().lower())
            for ld in (data.get("lines") or [])
            if str(ld.get("description") or "").strip()
        )

        candidates = (
            self.db.query(models.Invoice)
            .options(
                joinedload(models.Invoice.customer),
                joinedload(models.Invoice.lines),
            )
            .filter(
                models.Invoice.issuer_id == issuer_id,
                models.Invoice.invoice_type == "revenue",
                models.Invoice.channel.is_distinct_from("storefront"),
                models.Invoice.amount == amount,
                models.Invoice.currency == data.get("currency", "NGN"),
                models.Invoice.created_at >= cutoff,
            )
            .order_by(models.Invoice.created_at.desc())
            .limit(5)
            .all()
        )

        for inv in candidates:
            cust = getattr(inv, "customer", None)
            if str(getattr(cust, "name", "") or "").strip().lower() != name:
                continue
            cphone = str(getattr(cust, "phone", "") or "").strip() or None
            cemail = str(getattr(cust, "email", "") or "").strip().lower() or None
            if phone and cphone and phone != cphone:
                continue
            if email and cemail and email != cemail:
                continue
            # Same set of item descriptions (when the request carried explicit
            # lines) — guards against deduping two different invoices that merely
            # share an amount + customer inside the window.
            if want_descs:
                have_descs = sorted(
                    (str(ln.description or "").strip().lower())
                    for ln in (inv.lines or [])
                    if str(ln.description or "").strip()
                )
                if have_descs != want_descs:
                    continue
            return inv
        return None

    def create_invoice(
        self,
        issuer_id: int,
        data: dict[str, object],
        async_pdf: bool = False,
        created_by_user_id: int | None = None,
        consume_balance: bool = True,
        *,
        settle_paid: bool = False,
    ) -> models.Invoice:
        invoice_type = data.get("invoice_type", "revenue")
        if invoice_type == "revenue" and not settle_paid and data.get("currency", "NGN") != "NGN":
            raise ValueError("Enter invoice prices in naira. Customers choose how to pay at checkout.")
        if settle_paid and (invoice_type != "revenue" or data.get("channel") != "quick_sale"):
            raise ValueError("Immediate settlement is only supported for quick sales")
        source_message_key: str | None = None
        if data.get("source_message_key") is not None:
            raw_source_key = data["source_message_key"]
            if not isinstance(raw_source_key, str) or not raw_source_key or len(raw_source_key) > 64:
                raise ValueError("Invalid invoice operation key")
            source_message_key = raw_source_key
        if source_message_key:
            self.db.query(models.User).filter(models.User.id == issuer_id).with_for_update().one()
            existing = (
                self.db.query(models.Invoice)
                .filter(
                    models.Invoice.issuer_id == issuer_id,
                    models.Invoice.source_message_key == source_message_key,
                )
                .one_or_none()
            )
            if existing is not None:
                if settle_paid:
                    self._validate_sale_replay(existing, data)
                return existing

        # Idempotency safety net. A double-submit — a fast double-tap (the button's
        # disabled state only applies on the next render), an auto-retried request
        # after a 401 token refresh, or a flaky mobile network — can hit this path
        # twice and create duplicate invoices that BOTH go out to the customer. If
        # an identical revenue invoice for this issuer was created seconds ago,
        # return it instead of creating a second one.
        request_id = data.get("storefront_request_id")
        delivery_address = None
        reference_photo = None
        pending = None
        if invoice_type == "revenue" and not source_message_key and request_id is None:
            existing = self._find_recent_duplicate(issuer_id, data)
            if existing is not None:
                logger.info(
                    "Deduped duplicate invoice create for issuer %s -> existing %s",
                    issuer_id,
                    existing.invoice_id,
                )
                return existing

        from app.utils.feature_gate import MIN_SALE_NAIRA, paid_this_month, platform_fee_kobo

        # A balance invoice's amount is computed from the order below and always meets the minimum.
        below_minimum = Decimal(str(data["amount"])) < MIN_SALE_NAIRA
        # Job cards and quotes may invoice free or small work; it pays the minimum manual fee from the wallet.
        small_job = bool(data.get("below_minimum_sale")) and request_id is None and not settle_paid
        if invoice_type == "revenue" and not data.get("request_balance") and below_minimum and not small_job:
            raise ValueError(f"Minimum sale amount is ₦{MIN_SALE_NAIRA}.")

        online = False
        if invoice_type == "revenue" and not settle_paid and data.get("channel") != "storefront":
            owner = self.db.query(models.User).filter_by(id=issuer_id).populate_existing().with_for_update().one()
            online = owner.online_payments_active
            if request_id is not None:
                balance = bool(data.get("request_balance"))
                pending = self.db.query(models.StorefrontRequest).filter_by(
                    id=request_id, user_id=issuer_id, status="invoiced" if balance else "pending",
                ).with_for_update().one_or_none()
                if not pending:
                    raise ValueError("This order request is no longer available. Refresh your orders.")
                # Orders the business logged from a DM or call can't go through online checkout,
                # so they get an invoice with a payment link instead.
                if online and pending.source != "seller":
                    raise ValueError("Online payments are enabled. Ask the buyer to check out online.")
                # Consume the request (and its draft) in the same transaction as the wallet debit.
                data = _request_invoice_terms(pending, data, balance)
                pending.draft_invoice = None
                delivery_address = pending.delivery_address
                reference_photo = None if balance else pending.reference_photo
            if online and small_job and below_minimum:
                online = False  # Too small for online checkout: charge the minimum manual fee instead.
            if online:
                consume_balance = False
        # The fee follows the value invoiced: an amount below the items' total can't shrink it.
        fee_amount = _fee_base(data)
        paid_count = None
        if invoice_type == "revenue" and data.get("channel") != "storefront":
            if settle_paid and not source_message_key:
                self.db.query(models.User.id).filter_by(id=issuer_id).with_for_update().one()
            paid_count = paid_this_month(self.db, issuer_id)
            if settle_paid and data.get("quoted_fee_kobo") is not None:
                if platform_fee_kobo(fee_amount, "manual", paid_count=paid_count) != data["quoted_fee_kobo"]:
                    raise ValueError("The wallet fee changed. Cancel this draft and review the sale again.")
        if consume_balance:
            self.enforce_quota(issuer_id, invoice_type, amount=fee_amount, paid_count=paid_count or 0)

        if invoice_type == "revenue":
            customer = self._get_or_create_customer(
                data.get("customer_name"),
                data.get("customer_phone"),
                data.get("customer_email"),
            )
        else:
            vendor_name = data.get("vendor_name") or data.get("merchant") or "Expense Vendor"
            customer = self._get_or_create_customer(vendor_name, None, None)

        discount_raw = data.get("discount_amount")
        discount_amount = Decimal(str(discount_raw)) if discount_raw else None

        # ── VAT calculation (opt-in: only for VAT-registered businesses) ──
        # SuoOps calculates VAT from what the business charges — not what the law assumes.
        from app.models.tax_models import TaxProfile

        tax_profile = self.db.query(TaxProfile).filter(TaxProfile.user_id == issuer_id).first()
        is_vat_registered = tax_profile.vat_registered if tax_profile else False

        default_description = (data.get("description") or "Item").strip() or "Item"

        if is_vat_registered:
            # VAT enabled: auto-detect category from item descriptions, then calculate
            lines_data_preview = data.get("lines") or [{"description": default_description}]
            combined_desc = " ".join(ld.get("description", "") for ld in lines_data_preview)
            vat_category = data.get("vat_category") or VATCalculator.detect_category(combined_desc)

            inv_amount = Decimal(str(data.get("amount")))
            taxable_amount = inv_amount - (discount_amount or Decimal(0))
            vat_result = VATCalculator.calculate(taxable_amount, vat_category)
        else:
            # VAT OFF by default — no VAT assumptions for non-registered businesses
            vat_category = "none"
            vat_result = {"vat_rate": Decimal("0"), "vat_amount": Decimal("0")}

        # Determine initial status based on invoice type and contact info
        customer_phone = data.get("customer_phone")
        customer_email = data.get("customer_email")
        has_contact_info = bool(customer_phone or customer_email)

        if invoice_type == "expense":
            status = "paid"
            paid_at = dt.datetime.now(dt.timezone.utc)
        elif online or has_contact_info or data.get("currency") == "USDT":
            # Has contact info - pending notification
            status = "pending"
            paid_at = None
        else:
            # No contact info - skip to awaiting confirmation (manual payment tracking)
            status = "awaiting_confirmation"
            paid_at = None

        # ── Professional defaults ──────────────────────────────────────
        # Respect the seller's choice on due date: if they don't set one, DON'T
        # invent one. An auto due-date makes the invoice go "overdue" and fires
        # payment-reminder notifications the seller never asked for. Storefront
        # orders are paid instantly, so they never carry a due date either.
        due_date = data.get("due_date") or paid_at

        # Professional payment instruction default for revenue invoices — only
        # reference a due date when one actually exists.
        notes = data.get("notes")
        if not notes and invoice_type == "revenue":
            notes = (
                "Payment is due by the date shown above. Thank you for your business."
                if due_date is not None
                else "Thank you for your business."
            )

        invoice = models.Invoice(
            invoice_id=generate_id("INV" if invoice_type == "revenue" else "EXP"),
            issuer_id=issuer_id,
            created_by_user_id=created_by_user_id or issuer_id,  # Track actual creator
            customer=customer,
            amount=Decimal(str(data.get("amount"))),
            currency=data.get("currency", "NGN"),
            discount_amount=discount_amount,
            due_date=due_date,
            status=status,
            paid_at=paid_at,
            invoice_type=invoice_type,
            pricing_paid_count=paid_count,
            storefront_delivery_address=delivery_address,
            storefront_photo=reference_photo,
            category=data.get("category"),
            vendor_name=data.get("vendor_name"),
            merchant=data.get("merchant"),
            receipt_url=data.get("receipt_url"),
            receipt_text=data.get("receipt_text"),
            input_method=data.get("input_method"),
            channel=data.get("channel"),
            payment_method=data.get("payment_method"),
            verified=data.get("verified", False),
            expense_flag_reason=data.get("expense_flag_reason"),
            notes=notes,
            vat_rate=float(vat_result["vat_rate"]),
            vat_amount=vat_result["vat_amount"],
            vat_category=str(vat_category),
        )

        # Lock in the SuoOps commission for this invoice at creation so reports
        # read the fee actually charged, not a recompute at the current rate.
        if online:
            invoice.online_fee_kobo = online_invoice_fee(int(fee_amount * 100), paid_count=paid_count or 0)
            invoice.platform_fee_kobo = 0
        elif invoice.currency == "USDT":
            invoice.platform_fee_kobo = 0
        elif invoice_type == "revenue":
            fee_channel = "storefront" if data.get("channel") == "storefront" else "manual"
            invoice.platform_fee_kobo = platform_fee_kobo(
                fee_amount, channel=fee_channel, paid_count=paid_count or 0,
            )

        lines_data = data.get("lines") or [
            {"description": default_description, "quantity": 1, "unit_price": invoice.amount}
        ]
        for line_data in lines_data:
            description = (line_data.get("description") or default_description).strip() or default_description
            invoice.lines.append(
                models.InvoiceLine(
                    description=description,
                    quantity=line_data.get("quantity", 1),
                    unit_price=Decimal(str(line_data["unit_price"])),
                    product_id=line_data.get("product_id"),  # Link to inventory product
                )
            )

        if invoice_type == "expense":
            from app.services.expense_verification import apply_review_policy

            apply_review_policy(self.db, invoice)
        self.db.add(invoice)
        if pending is not None:
            from app.services import stays

            # Stays: re-check the dates under the unit lock, restart the payment hold and
            # record the refundable caution fee this invoice collects.
            stays.on_request_invoiced(self.db, pending, invoice, balance=pending.status == "invoiced")
        if pending is not None and pending.status == "invoiced":
            pending.balance_invoice = invoice
        elif pending is not None:
            # Keep the request so the buyer can track it; the photo now lives on the invoice.
            pending.status = "invoiced"
            pending.invoice = invoice
            pending.reference_photo = None
            if pending.repeat_order_id is not None:
                from app.services import repeat_orders

                repeat_orders.on_request_invoiced(self.db, pending)
        invoice.source_message_key = source_message_key
        try:
            if invoice_type == "expense" and data.get("purchase_order_id") is not None:
                from app.models.inventory_models import PurchaseOrder, PurchaseOrderStatus

                order = self.db.query(PurchaseOrder).filter(
                    PurchaseOrder.id == data["purchase_order_id"], PurchaseOrder.user_id == issuer_id,
                ).populate_existing().with_for_update().one_or_none()
                if (order is None or order.status != PurchaseOrderStatus.RECEIVED
                        or order.expense_invoice_id is not None):
                    raise ValueError("Choose a received purchase order without a linked expense")
                self.db.flush()
                order.expense_invoice_id = invoice.id
            if settle_paid:
                self._prepare_paid_sale(invoice, created_by_user_id or issuer_id)
            if invoice_type == "revenue" and consume_balance:
                self.deduct_invoice_balance(
                    issuer_id, amount=fee_amount, paid_count=paid_count or 0, commit=False,
                    reference=invoice.invoice_id,
                )
            if invoice_type == "revenue" and data.get("queue_whatsapp_delivery") and customer.phone:
                from app.services.invoice_whatsapp import queue_invoice_delivery

                self.db.flush()
                queue_invoice_delivery(self.db, invoice, customer.phone)
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            if source_message_key:
                existing = (
                    self.db.query(models.Invoice)
                    .filter(
                        models.Invoice.issuer_id == issuer_id,
                        models.Invoice.source_message_key == source_message_key,
                    )
                    .one_or_none()
                )
                if existing is not None:
                    if settle_paid:
                        self._validate_sale_replay(existing, data)
                    return existing
            raise
        except (ValueError, SQLAlchemyError, SuoOpsException):
            self.db.rollback()
            raise
        self.db.refresh(invoice)

        if invoice.status == "expense_draft":
            if self.cache:
                self.cache.invalidate_user_invoices(issuer_id)
            return invoice

        # Process inventory updates ONLY for expense invoices at creation time
        # Revenue invoices have inventory deducted when marked as PAID (see status.py)
        # This ensures proper workflow: Invoice Created -> Payment Received -> Stock Deducted
        if invoice_type == "expense" and hasattr(self, "process_inventory_for_invoice"):
            self.process_inventory_for_invoice(invoice, lines_data)

        if self.cache:
            self.cache.invalidate_user_invoices(issuer_id)

        user = self.db.query(models.User).filter(models.User.id == issuer_id).one()
        if invoice_type == "revenue" and consume_balance:
            self._sync_wallet_balance(user)
        metrics.invoice_created_by_plan(user.plan.value)
        total_amount = sum(float(line.unit_price) * line.quantity for line in invoice.lines)
        metrics.record_invoice_amount(total_amount)

        if invoice_type == "revenue" and invoice.channel in ("storefront", "quick_sale"):
            # Storefront orders and quick sales have no pre-payment PDF — the
            # deliverable (receipt) is produced on payment. A quick sale is
            # marked paid in the same request it's created in, so there's never
            # a "please pay" document to send; it also means we don't need the
            # business's bank details just to record a cash sale. Other
            # business invoices (even online-only) keep a PDF; it just hides
            # the bank and shows the pay link instead.
            invoice.pdf_url = None
        elif async_pdf:
            self._queue_pdf_generation(invoice, invoice_type, user)
        else:
            # PDF generation must never block invoice creation — the invoice row
            # is already committed above. If synchronous generation fails (e.g.
            # logo/S3 or renderer hiccup) fall back to async so the business still
            # gets a created invoice instead of a 500.
            try:
                invoice.pdf_url = self._generate_pdf(invoice, invoice_type, user)
            except Exception:
                logger.exception(
                    "Synchronous PDF generation failed for invoice %s; " "falling back to async generation",
                    invoice.invoice_id,
                )
                try:
                    self._queue_pdf_generation(invoice, invoice_type, user)
                except Exception:
                    logger.exception(
                        "Async PDF fallback also failed to enqueue for invoice %s",
                        invoice.invoice_id,
                    )
                    invoice.pdf_url = None

        self.db.commit()
        self.db.refresh(invoice)
        invoice = (
            self.db.query(models.Invoice)
            .options(
                joinedload(models.Invoice.customer),
                joinedload(models.Invoice.issuer),
            )
            .filter(models.Invoice.id == invoice.id)
            .one()
        )

        logger.info(
            "Created %s invoice %s for issuer %s",
            invoice_type,
            invoice.invoice_id,
            issuer_id,
        )
        if invoice_type == "revenue":
            # Refresh user to get updated balance
            self.db.refresh(user)
            logger.info(
                "Revenue invoice - remaining balance: %d",
                getattr(user, "invoice_balance", 0),
            )
            metrics.invoice_created()

            from app.workers.tasks.engagement_tasks import (
                CELEBRATE_FIRST_INVOICE,
                CELEBRATE_FIRST_STORE_ORDER,
                queue_celebration,
            )

            # Never raises; the task itself checks it really is the first one.
            queue_celebration(
                issuer_id,
                CELEBRATE_FIRST_STORE_ORDER if invoice.channel == "storefront" else CELEBRATE_FIRST_INVOICE,
            )

            # Once-a-day WhatsApp professionalism-score nudge for the business
            # owner when they create a manual invoice (deduped inside the task).
            # Skip storefront orders — those are placed by the customer.
            if invoice.channel != "storefront":
                try:
                    from app.workers.tasks.welcome_tasks import (
                        send_daily_professionalism_score,
                    )

                    send_daily_professionalism_score.delay(issuer_id)
                except Exception:
                    logger.exception("Failed to enqueue professionalism-score nudge for %s", issuer_id)

        if self.cache:
            self.cache.invalidate_user_invoices(issuer_id)

        if settle_paid:
            self._complete_paid_invoice(invoice)
        return invoice

    @staticmethod
    def _validate_sale_replay(invoice: models.Invoice, data: dict[str, object]) -> None:
        saved_lines = [
            (line.product_id, line.description, line.quantity, line.unit_price)
            for line in sorted(invoice.lines, key=lambda line: line.id)
        ]
        requested_lines = [
            (line.get("product_id"), line["description"].strip(), line["quantity"], Decimal(str(line["unit_price"])))
            for line in data["lines"]
        ]
        if (
            invoice.channel != "quick_sale"
            or invoice.amount != Decimal(str(data["amount"]))
            or invoice.currency != data["currency"]
            or invoice.payment_method != data["payment_method"]
            or invoice.customer.name != data["customer_name"]
            or saved_lines != requested_lines
        ):
            raise SaleOperationConflictError(invoice.invoice_id)

    def _queue_pdf_generation(self, invoice: models.Invoice, invoice_type: str, user: models.User) -> None:
        from app.storage.s3_client import s3_client
        from app.workers.tasks import generate_invoice_pdf_async

        bank_details = None
        online_only = invoice.online_fee_kobo is not None or hide_merchant_bank(user, invoice.channel)
        if invoice_type == "revenue" and not online_only and invoice.currency != "USDT":
            bank_details = self._ensure_bank_details(user)

        # Generate fresh presigned URL for logo
        logo_url = None
        if user.logo_url:
            logo_key = s3_client.extract_key_from_url(user.logo_url)
            if logo_key:
                logo_url = s3_client.get_presigned_url(logo_key, expires_in=3600)
            if not logo_url:
                logo_url = user.logo_url  # Fallback to stored URL

        generate_invoice_pdf_async.delay(
            invoice_id=invoice.id,
            bank_details=bank_details,
            logo_url=logo_url,
            user_plan=user.plan.value,
        )
        invoice.pdf_url = None
        logger.info("Queued async PDF generation for invoice %s", invoice.invoice_id)

    def _generate_pdf(self, invoice: models.Invoice, invoice_type: str, user: models.User) -> str | None:
        from app.storage.s3_client import s3_client

        online_only = invoice.online_fee_kobo is not None or hide_merchant_bank(user, invoice.channel)
        bank_details = (
            self._ensure_bank_details(user)
            if invoice_type == "revenue" and not online_only and invoice.currency != "USDT" else None
        )

        # Generate fresh presigned URL for logo
        logo_url = None
        if user.logo_url:
            logo_key = s3_client.extract_key_from_url(user.logo_url)
            if logo_key:
                logo_url = s3_client.get_presigned_url(logo_key, expires_in=3600)
            if not logo_url:
                logo_url = user.logo_url  # Fallback to stored URL

        return self.pdf_service.generate_invoice_pdf(
            invoice,
            bank_details=bank_details,
            logo_url=logo_url,
            user_plan=user.plan.value,
        )

    def _ensure_bank_details(self, user: models.User) -> dict[str, str]:
        if not user.bank_name or not user.account_number:
            raise MissingBankDetailsError()
        return {
            "bank_name": user.bank_name,
            "account_number": user.account_number,
            "account_name": user.account_name,
        }

    def _normalize_phone(self, phone: str) -> str:
        """Normalize phone number to consistent format for storage and lookup."""
        from app.utils.phone import normalize_phone

        return normalize_phone(phone)

    def _get_or_create_customer(self, name: str, phone: str | None, email: str | None = None) -> models.Customer:
        # Normalize phone for consistent lookup/storage
        normalized_phone = self._normalize_phone(phone) if phone else None

        # Build phone candidates for lookup (handle existing records with different formats)
        phone_candidates = set()
        if normalized_phone:
            phone_candidates.add(normalized_phone)
            # Also check legacy/local formats in case old records exist
            if normalized_phone.startswith("+234") and len(normalized_phone) == 14:
                digits_only = normalized_phone[1:]
                phone_candidates.add(digits_only)  # 234XXXXXXXXXX
                phone_candidates.add("0" + digits_only[3:])  # 0XXXXXXXXXX
            phone_candidates.add(phone)  # Original input too

        q = self.db.query(models.Customer).filter(models.Customer.name == name)
        if phone_candidates:
            q = q.filter(models.Customer.phone.in_(list(phone_candidates)))
        elif email:
            q = q.filter(models.Customer.email == email)
        else:
            # No phone or email provided - look for customer with same name AND no contact info
            # This prevents matching an existing customer with a different phone/email
            q = q.filter(models.Customer.phone.is_(None), models.Customer.email.is_(None))
        existing = q.first()
        if existing:
            if email and not existing.email:
                existing.email = email
            # Update phone to normalized format if different
            if normalized_phone and existing.phone != normalized_phone:
                existing.phone = normalized_phone
            return existing
        customer = models.Customer(name=name, phone=normalized_phone, email=email)
        self.db.add(customer)
        self.db.flush()
        return customer


def _fee_base(data: dict) -> Decimal:
    """The amount the fee is charged on: the amount due, or the items' value after discount if higher."""
    amount = Decimal(str(data["amount"]))
    lines = data.get("lines") or []
    items = sum((Decimal(str(line["unit_price"])) * int(line.get("quantity") or 1) for line in lines), Decimal(0))
    return max(amount, items - Decimal(str(data.get("discount_amount") or 0)))


def _request_invoice_terms(request: models.StorefrontRequest, data: dict, balance: bool) -> dict:
    """Invoice terms for a storefront request: the full order, its deposit, or its balance.

    The seller's reviewed lines become the agreed order. With ``deposit_amount``
    the first invoice asks only for the deposit; the balance invoice later asks
    for exactly the rest, computed here so the client cannot change it.
    """
    from app.utils.feature_gate import MIN_SALE_NAIRA

    def one_line(amount: Decimal, label: str, note: str) -> dict:
        lines = [{"description": label, "quantity": 1, "unit_price": amount, "product_id": None}]
        return {**data, "amount": amount, "discount_amount": None, "lines": lines, "notes": note}

    if balance:
        open_balance = request.balance_invoice is not None and request.balance_invoice.status != "cancelled"
        if request.deposit_amount is None or open_balance:
            raise ValueError("This order has no balance left to invoice.")
        if request.invoice is None or request.invoice.status != "paid":
            raise ValueError("Record the deposit payment before sending the balance invoice.")
        remaining = request.order_total - request.deposit_amount
        return one_line(remaining, f"Balance for order #{request.id}", (
            f"Order total ₦{request.order_total:,.2f}. Deposit of ₦{request.deposit_amount:,.2f} received."
        ))
    from app.services.item_options import carry_over

    lines = data.get("lines") or []
    request.lines = carry_over(request.lines, [
        {"description": line["description"], "quantity": line["quantity"],
         "unit_price": str(line["unit_price"]), "product_id": line.get("product_id")}
        for line in lines
    ]) or request.lines
    if data.get("deposit_amount") is None:
        return data
    if data.get("discount_amount"):
        raise ValueError("Remove the discount before asking for a deposit; adjust the prices instead.")
    total = Decimal(str(data["amount"]))
    deposit = Decimal(str(data["deposit_amount"]))
    if not MIN_SALE_NAIRA <= deposit <= total - MIN_SALE_NAIRA:
        raise ValueError(f"The deposit and the balance must each be at least ₦{MIN_SALE_NAIRA}.")
    request.order_total, request.deposit_amount = total, deposit
    items = "; ".join(f"{line['quantity']} × {line['description']}" for line in lines)
    return one_line(deposit, f"Deposit for order #{request.id}", (
        f"Order total ₦{total:,.2f} ({items}). "
        f"The balance of ₦{total - deposit:,.2f} is invoiced after this deposit is paid."
    ))
