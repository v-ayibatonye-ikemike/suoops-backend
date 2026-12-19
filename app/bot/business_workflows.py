"""Confirmed WhatsApp actions over the existing seller workspace services."""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id
from app.api.routes_inventory.dependencies import require_inventory_admin
from app.bot.conversation_commands import match_command
from app.bot.draft_store import DraftStorageError, load_draft, save_draft
from app.bot.invoice_intent_processor import get_pending_price_session
from app.bot.onboarding_flow import get_onboarding_session, start_guided_invoice
from app.bot.product_invoice_flow import get_cart
from app.bot.whatsapp_client import WhatsAppClient
from app.core.config import settings
from app.core.exceptions import SuoOpsException
from app.models.expense_schemas import ExpenseCreate
from app.models.inventory_models import Product, PurchaseOrder, Supplier
from app.models.inventory_schemas import SupplierCreate
from app.models.models import Customer, Invoice
from app.models.schemas.invoice import QuickSaleCreate
from app.services.analytics_service import calculate_customer_insights
from app.services.inventory import InventoryService
from app.services.invoice_service import build_invoice_service
from app.services.purchase_expense_service import link_purchase_expense, record_purchase_expense
from app.services.quick_sale_service import record_quick_sale
from app.utils.feature_gate import platform_fee_kobo, require_plan_feature

logger = logging.getLogger(__name__)
KIND = "business_action"
TTL = 900
Action = Literal["purchase", "supplier", "assign", "receive", "expense", "link", "sale"]

GUIDE = (
    "*Connected business commands*\n"
    "*purchases* / *purchases 2* - purchase orders\n"
    "*purchase 3 Soap, 2 Cream* - prepare a purchase draft\n"
    "*suppliers* / *suppliers 2* - supplier directory\n"
    "*supplier Ada Supplies | 08012345678* - add supplier (phone optional)\n"
    "*assign 12 supplier 4* - assign supplier #4 to purchase #12\n"
    "*receive 12* - receive all outstanding goods\n"
    "*purchase expense 12 20000 2026-12-09* - record money already paid\n"
    "*link expense 52 purchase 12* - link spending already recorded\n"
    "*customers Joy* - search name, phone or email; *next customers* for more\n"
    "*repeat invoice 42* - draft another invoice for customer #42\n"
    "*paid sale cash 2 Soap* - record an already-paid catalogue sale\n"
    "Payment methods: cash, transfer, card, other. Catalogue sale prices are in NGN.\n"
    "Use exact product names, SKUs or #product IDs. Separate items with commas.\n\n"
    "Writes show a review and require *confirm CODE*. *cancel draft* discards an unfinished action."
)


class BusinessDraft(BaseModel):
    user_id: int
    owner_id: int
    action: Action
    operation_id: UUID
    token: str
    payload: dict[str, Any]
    preview: str
    result: str | None = None


def current_action(sender: str) -> BusinessDraft | None:
    data = load_draft(KIND, sender)
    if data is None:
        return None
    try:
        return BusinessDraft.model_validate(data)
    except ValidationError as exc:
        raise DraftStorageError("This business draft is invalid. Cancel it before starting again.") from exc


class BusinessWorkflows:
    def __init__(self, db: Session, client: WhatsAppClient, resolve_actor: Callable[[str], int | None]):
        self.db = db
        self.client = client
        self.resolve_actor = resolve_actor

    def _send(self, sender: str, message: str) -> None:
        self.client.send_text(sender, message)

    def resume(self, sender: str) -> bool:
        draft = current_action(sender)
        if draft is None:
            return False
        actor = self.resolve_actor(sender)
        if actor is None or actor != draft.user_id or get_data_owner_id(actor, self.db) != draft.owner_id:
            self._send(sender, "Your business account changed. Type *cancel draft* before starting again.")
        else:
            self._send(sender, draft.result or self._review(draft))
        return True

    @staticmethod
    def _review(draft: BusinessDraft) -> str:
        return (
            f"{draft.preview}\n\nNothing has been changed yet.\n"
            f"Reply *confirm {draft.token}* to save, or *cancel draft*.\nThis review expires after 15 minutes."
        )

    def _invoice_draft_open(self, sender: str) -> bool:
        return bool(
            get_onboarding_session(sender) or get_cart(sender) or get_pending_price_session(sender)
            or load_draft("clarification", sender)
        )

    def try_handle(self, sender: str, text: str) -> bool:
        normalized = text.strip().lower()
        command = match_command(text)
        if command == "cancel draft":
            return False
        draft = current_action(sender)
        recognized = bool(re.match(
            r"^(?:business|purchases?|suppliers?|assign|receive|link expense|paid sale|customers|"
            r"next customers|repeat invoice|confirm)\b", normalized,
        ))
        if draft and draft.result is None and not recognized:
            if command in {"help", "continue"}:
                return self.resume(sender)
            if command in {
                "status", "owed", "report", "orders", "account", "wallet", "storefront", "tax report",
                "support", "setup", "full guide",
            }:
                return False
            self.resume(sender)
            return True
        if not recognized:
            return False
        actor = self.resolve_actor(sender)
        if actor is None:
            self._send(sender, "Link this WhatsApp number to your business at suoops.com first.")
            return True
        owner = get_data_owner_id(actor, self.db)
        try:
            if len(text) > 2000:
                raise ValueError("This command is too long. Use fewer items.")
            if normalized in {"business", "business help"}:
                self._send(sender, GUIDE)
            elif re.fullmatch(r"purchases(?: \d+)?", normalized):
                self._orders(sender, owner, int(normalized.split()[1]) if " " in normalized else 1)
            elif re.fullmatch(r"suppliers(?: \d+)?", normalized):
                self._suppliers(sender, owner, int(normalized.split()[1]) if " " in normalized else 1)
            elif normalized == "next customers" or re.fullmatch(r"customers(?:\s+.+)?", text, re.I):
                self._customers(sender, actor, owner, text)
            elif match := re.fullmatch(r"confirm\s+([a-f0-9]{6})", normalized):
                self._confirm(sender, actor, owner, draft, match[1])
            else:
                if draft and draft.result is None:
                    self.resume(sender)
                    return True
                if self._invoice_draft_open(sender):
                    raise ValueError("Your invoice draft is still open. Finish it or type *cancel draft* first.")
                if match := re.fullmatch(r"repeat invoice\s+([1-9]\d*)", normalized):
                    self._repeat(sender, actor, owner, int(match[1]))
                else:
                    self._prepare(sender, actor, owner, text)
        except HTTPException as exc:
            self.db.rollback()
            message = exc.detail.get("message", str(exc.detail)) if isinstance(exc.detail, dict) else str(exc.detail)
            logger.warning("WhatsApp business action rejected for actor %s: %s", actor, message)
            self._send(sender, message)
        except (ValueError, SuoOpsException) as exc:
            self.db.rollback()
            logger.warning("WhatsApp business action rejected for actor %s: %s", actor, exc)
            self._send(sender, f"{exc}\n\nType *business* for examples. No additional action was saved.")
        return True

    def _orders(self, sender: str, owner: int, page: int) -> None:
        if page < 1:
            raise ValueError("Purchase pages start at 1.")
        orders, total = InventoryService(self.db, owner).list_purchase_orders(page=page, page_size=10)
        lines = [f"*Purchase orders - page {page} ({total} total)*"]
        for order in orders:
            lines.append(
                f"#{order.id} {order.status.value} - {order.supplier.name if order.supplier else 'No supplier'}"
                f" - expense #{order.expense_invoice_id}" if order.expense_invoice_id else
                f"#{order.id} {order.status.value} - {order.supplier.name if order.supplier else 'No supplier'}"
            )
        if not orders:
            lines.append("No purchase orders on this page.")
        if page * 10 < total:
            lines.append(f"More: *purchases {page + 1}*")
        lines.append("Use *receive ID*, *assign ID supplier ID*, or *business* for all actions.")
        self._send(sender, "\n".join(lines))

    def _suppliers(self, sender: str, owner: int, page: int) -> None:
        if page < 1:
            raise ValueError("Supplier pages start at 1.")
        rows = self.db.query(Supplier).filter(
            Supplier.user_id == owner, Supplier.is_active.is_(True),
        ).order_by(Supplier.name, Supplier.id).offset((page - 1) * 10).limit(11).all()
        lines = [f"*Suppliers - page {page}*"]
        lines.extend(f"#{row.id} {row.name} - {row.phone or 'No phone saved'}" for row in rows[:10])
        if not rows:
            lines.append("No suppliers on this page.")
        if len(rows) > 10:
            lines.append(f"More: *suppliers {page + 1}*")
        self._send(sender, "\n".join(lines))

    def _customers(self, sender: str, actor: int, owner: int, text: str) -> None:
        require_plan_feature(self.db, owner, "customer_insights", "Customer Insights")
        if text.lower() == "next customers":
            directory = load_draft("customer_directory", sender)
            if not directory or directory["user_id"] != actor or directory["owner_id"] != owner:
                raise ValueError("Start with *customers* or *customers Joy*.")
            search, offset = directory["search"], directory["offset"] + 10
        else:
            search, offset = text[len("customers"):].strip(), 0
        if len(search) > 120:
            raise ValueError("Customer search must be 120 characters or fewer.")
        result = calculate_customer_insights(self.db, owner, 10, search=search, offset=offset)
        lines = [f"*Customers ({result['total_customers']} matching)*"]
        lines.extend(
            f"#{row['id']} {row['name'][:60]} - {row['status']}\n"
            f"{(row['phone'] or 'No phone')[:32]} | {(row['email'] or 'No email')[:120]}"
            for row in result["customers"]
        )
        if not result["customers"]:
            lines.append("No customers on this page.")
        if result["has_more"]:
            lines.append("More: *next customers*")
        lines.append("Use *repeat invoice ID* to prepare an invoice. No customer has been messaged.")
        save_draft("customer_directory", sender, {
            "user_id": actor, "owner_id": owner, "search": search, "offset": offset,
        }, TTL)
        self._send(sender, "\n".join(lines))

    def _repeat(self, sender: str, actor: int, owner: int, customer_id: int) -> None:
        customer = self.db.query(Customer).join(Invoice).filter(
            Customer.id == customer_id, Invoice.issuer_id == owner, Invoice.invoice_type == "revenue",
        ).first()
        if customer is None:
            raise ValueError("Customer not found in this business.")
        from app.utils.currency_fmt import get_user_currency

        start_guided_invoice(
            self.client, sender, actor, customer_name=customer.name,
            customer_phone=customer.phone, customer_email=customer.email,
            owner_id=owner, currency=get_user_currency(self.db, owner), db=self.db,
        )

    def _items(self, owner: int, text: str, *, purchase: bool) -> list[dict[str, Any]]:
        entries = text.split(",")
        if not 1 <= len(entries) <= 20:
            raise ValueError("Use 1 to 20 items per command.")
        items: dict[int, dict[str, Any]] = {}
        for entry in entries:
            match = re.fullmatch(r"\s*([1-9]\d{0,9})\s+(.+?)\s*", entry)
            if not match or int(match[1]) > 2_147_483_647:
                raise ValueError("Use a positive whole quantity and exact product name, e.g. *2 Soap*.")
            quantity, name = int(match[1]), match[2]
            identity = Product.id == int(name[1:]) if re.fullmatch(r"#[1-9]\d*", name) else or_(
                func.lower(Product.name) == name.lower(), func.lower(Product.sku) == name.lower(),
            )
            products = self.db.query(Product).filter(
                Product.user_id == owner, Product.is_active.is_(True), identity,
            ).limit(2).all()
            if len(products) != 1:
                raise ValueError(f"Product '{name}' is missing or ambiguous. Use its exact SKU or #ID.")
            product = products[0]
            if purchase and not product.track_stock:
                raise ValueError(f"{product.name} does not track stock.")
            previous = items.get(product.id, {}).get("quantity", 0)
            total = previous + quantity
            if total > 2_147_483_647:
                raise ValueError("The combined product quantity is too large.")
            if not purchase and product.track_stock and total > product.quantity_in_stock:
                raise ValueError(f"{product.name}: only {product.quantity_in_stock} in stock.")
            items[product.id] = {
                "product_id": product.id, "description": product.name,
                "quantity": total, "unit_price": str(product.selling_price),
            }
        return list(items.values())

    def _order(self, owner: int, order_id: int) -> PurchaseOrder:
        order = InventoryService(self.db, owner).get_purchase_order(order_id)
        if order is None:
            raise ValueError("Purchase order not found in this business.")
        return order

    def _prepare(self, sender: str, actor: int, owner: int, text: str) -> None:
        service = InventoryService(self.db, owner)
        payload: dict[str, Any]
        action: Action
        if match := re.fullmatch(r"paid sale\s+(cash|transfer|card|other)\s+(.+)", text, re.I):
            items = self._items(owner, match[2], purchase=False)
            sale = QuickSaleCreate.model_validate({
                "payment_method": match[1].lower(), "lines": items, "currency": "NGN",
                "amount": sum((Decimal(item["unit_price"]) * item["quantity"] for item in items), Decimal(0)),
            })
            action, payload = "sale", sale.model_dump(mode="json")
            payload["quoted_fee_kobo"] = platform_fee_kobo(sale.amount, channel="manual")
            fee = Decimal(payload["quoted_fee_kobo"]) / 100
            preview = "*Record money already received*\n" + "\n".join(
                f"{item['quantity']} x {item['description'][:60]} at NGN {item['unit_price']}" for item in items
            ) + f"\nTotal: NGN {sale.amount:.2f}\nMethod: {sale.payment_method}\nWallet fee: NGN {fee:.2f}"
            preview += "\nConfirm only if already paid. Stock and the wallet fee will be recorded once."
        else:
            require_inventory_admin(actor, self.db)
            if match := re.fullmatch(r"purchase\s+(?!expense\b)(.+)", text, re.I):
                items = self._items(owner, match[1], purchase=True)
                action, payload = "purchase", {
                    "quantities": {str(item["product_id"]): item["quantity"] for item in items},
                }
                preview = "*Save purchase draft*\n" + "\n".join(
                    f"{item['quantity']} x {item['description'][:60]}" for item in items
                ) + "\nUses current saved unit costs as estimates. No stock or payment will be recorded."
            elif match := re.fullmatch(r"supplier\s+([^|]+?)(?:\s*\|\s*(.+))?", text, re.I):
                supplier = SupplierCreate(name=match[1].strip(), phone=match[2].strip() if match[2] else None)
                action, payload = "supplier", supplier.model_dump(mode="json")
                preview = f"*Add supplier*\n{supplier.name}\n{supplier.phone or 'No phone'}"
            elif match := re.fullmatch(r"assign\s+([1-9]\d*)\s+supplier\s+([1-9]\d*)", text, re.I):
                order = self._order(owner, int(match[1]))
                supplier = service.get_supplier(int(match[2]))
                if supplier is None or not supplier.is_active:
                    raise ValueError("Choose an active supplier from this business.")
                action, payload = "assign", {"order_id": order.id, "supplier_id": supplier.id}
                preview = f"*Assign {supplier.name} to purchase #{order.id}*\nNo stock or spending will change."
            elif match := re.fullmatch(r"receive\s+([1-9]\d*)", text, re.I):
                order = self._order(owner, int(match[1]))
                action, payload = "receive", {"order_id": order.id}
                preview = f"*Receive all outstanding goods for purchase #{order.id}*\n" + "\n".join(
                    f"{line.quantity - line.quantity_received} x {line.product.name[:60]}" for line in order.lines
                ) + "\nConfirm only after all goods arrive. This changes stock, NOT supplier payments."
            elif match := re.fullmatch(
                r"purchase expense\s+([1-9]\d*)\s+((?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?)"
                r"\s+(\d{4}-\d{2}-\d{2})", text, re.I,
            ):
                order = self._order(owner, int(match[1]))
                amount = Decimal(match[2].replace(",", ""))
                if not 0 < amount < Decimal("10000000000000"):
                    raise ValueError("Use a positive expense amount with at most 13 whole digits.")
                expense = ExpenseCreate(
                    amount=amount, expense_date=dt.date.fromisoformat(match[3]), category="supplies",
                    description=f"Stock purchase {order.order_number}", merchant=order.supplier.name
                    if order.supplier else "Stock supplier",
                )
                action, payload = "expense", {"order_id": order.id, "expense": expense.model_dump(mode="json")}
                preview = (
                    f"*Record supplier expense for purchase #{order.id}*\nNGN {amount:.2f} on {expense.expense_date}\n"
                    "Confirm only if the supplier has ALREADY been paid and this spending is not recorded elsewhere. "
                    "Otherwise use *link expense ID purchase ID*. Stock will not be added again."
                )
            elif match := re.fullmatch(r"link expense\s+([1-9]\d*)\s+purchase\s+([1-9]\d*)", text, re.I):
                order = self._order(owner, int(match[2]))
                expense = self.db.query(Invoice).filter(
                    Invoice.id == int(match[1]), Invoice.issuer_id == owner, Invoice.invoice_type == "expense",
                ).first()
                if expense is None:
                    raise ValueError("Expense not found in this business.")
                action, payload = "link", {"order_id": order.id, "expense_id": expense.id}
                preview = (
                    f"*Link expense #{expense.id} (NGN {expense.amount:.2f}) to purchase #{order.id}*\n"
                    "This links existing spending. No new expense, payment, stock or wallet fee."
                )
            else:
                raise ValueError(GUIDE)
        draft = BusinessDraft(
            user_id=actor, owner_id=owner, action=action, operation_id=uuid4(), token=secrets.token_hex(3),
            payload=payload, preview=preview,
        )
        save_draft(KIND, sender, draft.model_dump(mode="json"), TTL)
        self._send(sender, self._review(draft))

    def _confirm(self, sender: str, actor: int, owner: int, draft: BusinessDraft | None, token: str) -> None:
        if draft is None or draft.token != token:
            raise ValueError("No matching action is waiting here. It may have expired. Start again and review it.")
        if draft.user_id != actor or draft.owner_id != owner:
            raise ValueError("Your business account changed. Cancel this draft before starting again.")
        if draft.action != "sale":
            require_inventory_admin(actor, self.db)
        if draft.result is not None:
            self._send(sender, draft.result)
            return
        service = InventoryService(self.db, owner)
        payload = draft.payload
        source = f"bot-action:{draft.operation_id}"
        if draft.action == "supplier":
            supplier = service.create_supplier(SupplierCreate.model_validate(payload), source_message_key=source)
            result = f"Supplier #{supplier.id} saved: {supplier.name}. Use *assign PURCHASE_ID supplier {supplier.id}*."
        elif draft.action == "purchase":
            quantities = {int(key): value for key, value in payload["quantities"].items()}
            order = service.generate_draft_purchase_order(
                list(quantities), quantities=quantities, source_message_key=source, notes="Confirmed through WhatsApp",
            )
            if order is None:
                raise ValueError("The selected products are no longer available. Review Inventory.")
            result = (
                f"Purchase draft #{order.id} saved. No stock or spending recorded. "
                f"Use *assign {order.id} supplier ID*."
            )
        elif draft.action == "assign":
            order = service.assign_purchase_order_supplier(payload["order_id"], payload["supplier_id"])
            result = f"Supplier assigned to purchase #{order.id}. No stock or spending recorded."
        elif draft.action == "receive":
            order = service.receive_purchase_order(payload["order_id"])
            result = f"Purchase #{order.id} received. Stock updated once. No supplier payment recorded."
        elif draft.action == "expense":
            invoice = record_purchase_expense(
                self.db, owner, actor, payload["order_id"],
                ExpenseCreate.model_validate(payload["expense"]), channel="whatsapp",
            )
            outcome = "saved"
            if invoice.status == "expense_draft":
                outcome = "saved as a draft. Add evidence before it counts in reports"
            result = (
                f"Purchase expense #{invoice.id} {outcome}. Stock was not added again.\n"
                f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/expenses?expense_id={invoice.id}"
            )
        elif draft.action == "link":
            order = link_purchase_expense(self.db, owner, payload["order_id"], payload["expense_id"])
            result = f"Expense #{order.expense_invoice_id} linked to purchase #{order.id}. No extra spending or stock."
        else:
            sale = QuickSaleCreate.model_validate({**payload, "operation_id": draft.operation_id})
            existing = self.db.query(Invoice.id).filter(
                Invoice.issuer_id == owner, Invoice.source_message_key == f"quick-sale:{draft.operation_id}",
            ).first()
            if existing is None and platform_fee_kobo(sale.amount, channel="manual") != payload["quoted_fee_kobo"]:
                raise ValueError("The wallet fee changed. Cancel this draft and review the sale again.")
            invoice = record_quick_sale(build_invoice_service(self.db, user_id=owner), owner, actor, sale)
            result = (
                f"Paid sale {invoice.invoice_id} saved: NGN {invoice.amount:.2f}. Stock and wallet fee recorded once.\n"
                f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/invoices/{invoice.invoice_id}"
            )
            if invoice.payment_review_status == "pending":
                result += "\nPayment is pending review; this action does not approve it."
            if not invoice.receipt_pdf_url:
                result += "\nThe sale is saved; its receipt is still being prepared."
        draft.result = result
        save_draft(KIND, sender, draft.model_dump(mode="json"), TTL)
        self._send(sender, result)
