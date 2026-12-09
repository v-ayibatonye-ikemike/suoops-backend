from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from celery import Task

from app.bot import business_workflows as workflows
from app.bot.business_workflows import current_action
from app.bot.draft_store import DraftStorageError, delete_draft, save_draft
from app.bot.message_delivery import message_context, set_invoice_key
from app.bot.nlp_service import NLPService
from app.bot.onboarding_flow import get_onboarding_session, handle_onboarding_reply
from app.bot.whatsapp_adapter import WhatsAppHandler
from app.models.inventory_models import Product, PurchaseOrder, StockMovement, Supplier
from app.models.models import Customer, Invoice, User
from app.services.expense_service import record_expense_invoice
from app.services.inventory import InventoryService
from app.services.inventory.stock_service import StockMovementService
from app.services.invoice_components.quota import InvoiceQuotaMixin
from app.services.invoice_components.status import InvoiceStatusMixin
from app.services.invoice_service import InvoiceService
from app.services.notification.service import NotificationService
from app.services.pdf_service import PDFService
from app.utils.feature_gate import platform_fee_kobo


class TestPDF(PDFService):
    __test__ = False

    def __init__(self):
        pass

    def generate_receipt_pdf(self, invoice):
        return f"https://example.test/receipt/{invoice.invoice_id}.pdf"

    def generate_invoice_pdf(self, *args, **kwargs):
        return None


@pytest.fixture
def business(db_session, monkeypatch):
    owner = User(name="Shop", phone="+2348012345678", phone_verified=True, wallet_balance_kobo=1_000_000)
    db_session.add(owner)
    db_session.flush()
    product = Product(
        user_id=owner.id, name="Soap", sku="SOAP", selling_price=Decimal("2500"),
        cost_price=Decimal("1000"), quantity_in_stock=10, reorder_quantity=5, track_stock=True,
    )
    db_session.add(product)
    db_session.commit()
    handler = WhatsAppHandler(Mock(), NLPService(), db_session)
    monkeypatch.setattr(StockMovementService, "_maybe_notify_restock", Mock())
    monkeypatch.setattr(Task, "apply_async", Mock(return_value=Mock()))
    monkeypatch.setattr(InvoiceQuotaMixin, "_sync_wallet_balance", lambda *args: None)
    monkeypatch.setattr(InvoiceStatusMixin, "_notify_business_with_receipt", lambda *args: None)
    monkeypatch.setattr(InvoiceStatusMixin, "_check_and_send_low_stock_alerts", lambda *args: None)
    monkeypatch.setattr(NotificationService, "send_receipt_notification", AsyncMock(return_value={}))
    monkeypatch.setattr(NotificationService, "send_invoice_email", AsyncMock(return_value=True))
    monkeypatch.setattr(InvoiceService, "_generate_pdf", lambda *args: None)
    monkeypatch.setattr(workflows, "build_invoice_service", lambda db, user_id: InvoiceService(db, TestPDF()))
    handler.expense_processor.handle = AsyncMock(return_value=False)
    handler.nlp.parse_text = Mock(wraps=handler.nlp.parse_text)
    return handler, owner, product, db_session


async def say(handler, user, text):
    await handler._handle_text_message(user.phone, {"text": text})


async def confirm(handler, user):
    draft = current_action(user.phone)
    assert draft is not None
    await say(handler, user, f"confirm {draft.token}")
    return draft


@pytest.mark.asyncio
async def test_bot_connects_supplier_purchase_receiving_and_paid_expense(business):
    handler, owner, product, db = business
    await say(handler, owner, "supplier Ada Supplies | 08011111111")
    assert db.query(Supplier).count() == 0
    await confirm(handler, owner)
    supplier = db.query(Supplier).one()
    await say(handler, owner, "purchase 3 Soap")
    assert db.query(PurchaseOrder).count() == 0
    purchase_draft = await confirm(handler, owner)
    order = db.query(PurchaseOrder).one()
    await say(handler, owner, f"confirm {purchase_draft.token}")
    assert db.query(PurchaseOrder).count() == 1
    await say(handler, owner, f"assign {order.id} supplier {supplier.id}")
    await confirm(handler, owner)
    await say(handler, owner, f"receive {order.id}")
    assert product.quantity_in_stock == 10
    received = await confirm(handler, owner)
    await say(handler, owner, f"confirm {received.token}")
    db.expire_all()
    assert product.quantity_in_stock == 13
    assert db.query(StockMovement).count() == 1
    assert db.query(Invoice).count() == 0
    await say(handler, owner, f"purchase expense {order.id} 3000 2026-12-09")
    assert db.query(Invoice).count() == 0
    paid = await confirm(handler, owner)
    await say(handler, owner, f"confirm {paid.token}")
    invoice = db.query(Invoice).one()
    assert invoice.channel == "whatsapp"
    assert invoice.amount == 3000
    assert invoice.created_by_user_id == owner.id
    assert order.expense_invoice_id == invoice.id
    assert db.query(StockMovement).count() == 1
    handler.expense_processor.handle.assert_not_awaited()
    handler.nlp.parse_text.assert_not_called()


@pytest.mark.asyncio
async def test_linking_existing_expense_does_not_duplicate_spending_or_source_key(business):
    handler, owner, product, db = business
    service = InventoryService(db, owner.id)
    order = service.generate_draft_purchase_order([product.id])
    service.receive_purchase_order(order.id)
    expense = record_expense_invoice(
        db, user_id=owner.id, amount=5000, category="supplies", source_message_key="whatsapp:original",
    )
    await say(handler, owner, f"link expense {expense.id} purchase {order.id}")
    await confirm(handler, owner)
    assert order.expense_invoice_id == expense.id
    assert expense.source_message_key == "whatsapp:original"
    assert db.query(Invoice).count() == 1
    assert db.query(StockMovement).count() == 1


@pytest.mark.asyncio
async def test_paid_sale_is_bankless_confirmed_atomic_and_retry_safe(business):
    handler, owner, product, db = business
    before = owner.wallet_balance_kobo
    await say(handler, owner, "paid sale cash 2 Soap")
    assert db.query(Invoice).count() == 0
    assert product.quantity_in_stock == 10
    assert "Wallet fee: NGN 100.00" in handler.client.send_text.call_args.args[1]
    saved = await confirm(handler, owner)
    await say(handler, owner, f"confirm {saved.token}")
    db.expire_all()
    invoice = db.query(Invoice).one()
    assert invoice.status == "paid"
    assert invoice.channel == "quick_sale"
    assert invoice.amount == 5000
    assert invoice.receipt_pdf_url
    assert invoice.created_by_user_id == owner.id
    assert product.quantity_in_stock == 8
    assert owner.wallet_balance_kobo == before - platform_fee_kobo(5000, channel="manual")
    assert db.query(StockMovement).count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["purchase", "supplier", "sale", "receive", "expense"])
async def test_commit_followed_by_failed_draft_save_can_be_retried_without_duplication(business, monkeypatch, kind):
    handler, owner, product, db = business
    service = InventoryService(db, owner.id)
    order = service.generate_draft_purchase_order([product.id])
    if kind == "expense":
        service.receive_purchase_order(order.id)
    commands = {
        "purchase": "purchase 2 Soap", "supplier": "supplier Saved supplier",
        "sale": "paid sale cash 2 Soap", "receive": f"receive {order.id}",
        "expense": f"purchase expense {order.id} 5000 2026-12-09",
    }
    await say(handler, owner, commands[kind])
    draft = current_action(owner.phone)
    real_save = workflows.save_draft
    monkeypatch.setattr(workflows, "save_draft", Mock(side_effect=DraftStorageError("Redis unavailable")))
    with pytest.raises(DraftStorageError):
        await say(handler, owner, f"confirm {draft.token}")
    monkeypatch.setattr(workflows, "save_draft", real_save)
    if kind == "sale":
        monkeypatch.setattr(workflows, "platform_fee_kobo", lambda *args, **kwargs: 999_999)
        owner.wallet_balance_kobo = 0
        db.commit()
    await say(handler, owner, f"confirm {draft.token}")
    db.expire_all()
    assert db.query(Supplier).count() == (1 if kind == "supplier" else 0)
    assert db.query(PurchaseOrder).count() == (2 if kind == "purchase" else 1)
    assert db.query(Invoice).count() == (1 if kind in {"sale", "expense"} else 0)
    assert db.query(StockMovement).count() == (1 if kind in {"sale", "receive", "expense"} else 0)
    assert current_action(owner.phone).result is not None


@pytest.mark.asyncio
async def test_pending_action_survives_read_commands_and_requires_exact_confirmation(business):
    handler, owner, product, db = business
    await say(handler, owner, "purchase 3 Soap")
    original = current_action(owner.phone)
    await say(handler, owner, "purchases")
    await say(handler, owner, "confirm ffffff" if original.token != "ffffff" else "confirm aaaaaa")
    await say(handler, owner, "yes")
    await say(handler, owner, "Expense: 5000 for data")
    await say(handler, owner, "paid sale cash 1 Soap")
    assert db.query(Invoice).count() == db.query(PurchaseOrder).count() == 0
    assert current_action(owner.phone).token == original.token
    await say(handler, owner, "cancel draft")
    assert current_action(owner.phone) is None
    await say(handler, owner, f"confirm {original.token}")
    assert db.query(PurchaseOrder).count() == 0


@pytest.mark.asyncio
async def test_existing_invoice_draft_is_not_overwritten(business):
    from app.bot.onboarding_flow import start_guided_invoice

    handler, owner, _, db = business
    start_guided_invoice(handler.client, owner.phone, owner.id, customer_name="Joy")
    await say(handler, owner, "paid sale cash 1 Soap")
    assert current_action(owner.phone) is None
    assert get_onboarding_session(owner.phone).customer_name == "Joy"
    assert db.query(Invoice).count() == 0


@pytest.mark.asyncio
async def test_expired_confirmation_and_changed_stock_never_claim_success(business):
    handler, owner, product, db = business
    await say(handler, owner, "paid sale cash 2 Soap")
    draft = current_action(owner.phone)
    product.quantity_in_stock = 0
    db.commit()
    await say(handler, owner, f"confirm {draft.token}")
    assert db.query(Invoice).count() == 0
    assert current_action(owner.phone).result is None
    delete_draft(workflows.KIND, owner.phone)
    await say(handler, owner, f"confirm {draft.token}")
    assert "expired" in handler.client.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_customer_search_pagination_and_repeat_preserve_saved_contact(business):
    handler, owner, _, db = business
    for index in range(12):
        customer = Customer(name=f"Buyer {index}", phone=f"+234801200{index:04}", email=f"buyer{index}@example.test")
        db.add(customer)
        db.flush()
        db.add(Invoice(
            invoice_id=f"INV-CUSTOMER-{index}", issuer_id=owner.id, customer_id=customer.id,
            invoice_type="revenue", amount=1000, currency="NGN", status="paid",
        ))
    other = User(name="Other", phone="+2348012345679")
    db.add(other)
    db.flush()
    foreign = Customer(name="Private buyer", email="private@example.test")
    db.add(foreign)
    db.flush()
    db.add(Invoice(invoice_id="INV-PRIVATE", issuer_id=other.id, customer_id=foreign.id, amount=1000))
    db.commit()
    await say(handler, owner, "customers")
    assert "12 matching" in handler.client.send_text.call_args.args[1]
    assert "Private buyer" not in handler.client.send_text.call_args.args[1]
    await say(handler, owner, "next customers")
    assert "Buyer 11" in handler.client.send_text.call_args.args[1]
    await say(handler, owner, "customers buyer11@example.test")
    assert "1 matching" in handler.client.send_text.call_args.args[1]
    customer = db.query(Customer).filter_by(email="buyer11@example.test").one()
    await say(handler, owner, f"repeat invoice {customer.id}")
    draft = get_onboarding_session(owner.phone)
    assert draft.customer_name == customer.name
    assert draft.customer_email == customer.email
    assert draft.customer_phone == customer.phone
    assert draft.owner_id == owner.id
    handle_onboarding_reply(draft, handler.client, owner.phone, "2500 Soap", db=db)
    payload = handle_onboarding_reply(draft, handler.client, owner.phone, "send", db=db)
    assert payload["customer_email"] == customer.email
    assert payload["expected_owner_id"] == owner.id
    assert db.query(Invoice).count() == 13


@pytest.mark.asyncio
async def test_members_read_owner_records_and_sell_but_cannot_modify_purchasing(business):
    from app.models.team_models import Team, TeamMember

    handler, owner, product, db = business
    member = User(name="Member", phone="+2348012222222", phone_verified=True, wallet_balance_kobo=0)
    team = Team(name="Shop team", admin_user_id=owner.id)
    db.add_all([team, member])
    db.flush()
    db.add(TeamMember(user_id=member.id, team_id=team.id))
    order = PurchaseOrder(user_id=owner.id, order_number="PO-OWNER")
    db.add(order)
    db.commit()
    await say(handler, member, "purchases")
    assert f"#{order.id}" in handler.client.send_text.call_args.args[1]
    for command in ["purchase 1 Soap", "supplier New supplier", f"receive {order.id}",
                    f"assign {order.id} supplier 1", f"link expense 1 purchase {order.id}"]:
        await say(handler, member, command)
        assert current_action(member.phone) is None
        assert "admins" in handler.client.send_text.call_args.args[1]
    await say(handler, member, "paid sale cash 1 Soap")
    await confirm(handler, member)
    db.expire_all()
    invoice = db.query(Invoice).one()
    assert invoice.issuer_id == owner.id
    assert invoice.created_by_user_id == member.id
    assert member.wallet_balance_kobo == 0
    assert product.quantity_in_stock == 9


@pytest.mark.asyncio
async def test_member_repeat_invoices_use_owner_payout_wallet_and_actor_attribution(business, monkeypatch):
    from app.models.team_models import Team, TeamMember

    handler, owner, _, db = business
    owner.bank_name, owner.account_name, owner.account_number = "Test Bank", "Shop", "1234567890"
    member = User(name="Member", phone="+2348012222222", phone_verified=True, wallet_balance_kobo=0)
    team = Team(name="Shop team", admin_user_id=owner.id)
    customer = Customer(name="Joy", phone="+2348013333333", email="joy@example.test")
    db.add_all([team, member, customer])
    db.flush()
    db.add(TeamMember(user_id=member.id, team_id=team.id))
    db.add(Invoice(
        invoice_id="INV-OLD-CUSTOMER", issuer_id=owner.id, customer_id=customer.id, amount=2500, status="paid",
    ))
    db.commit()
    await say(handler, member, f"repeat invoice {customer.id}")
    await say(handler, member, "2500 Soap")
    await say(handler, member, "send")
    db.expire_all()
    invoice = db.query(Invoice).filter(Invoice.invoice_id != "INV-OLD-CUSTOMER").one()
    assert invoice.issuer_id == owner.id
    assert invoice.created_by_user_id == member.id
    assert invoice.customer.email == "joy@example.test"
    assert member.wallet_balance_kobo == 0
    with message_context("retry-confirmation"):
        set_invoice_key(invoice.source_message_key)
        monkeypatch.setattr("app.bot.whatsapp_adapter.extract_message", lambda payload: payload)
        await handler.handle_incoming({"from": member.phone, "text": "send", "type": "text"})
    assert db.query(Invoice).count() == 2
    assert invoice.invoice_id in handler.client.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_member_catalogue_uses_the_same_owner_products(business):
    from app.models.team_models import Team, TeamMember

    handler, owner, product, db = business
    member = User(name="Member", phone="+2348012222222", phone_verified=True)
    team = Team(name="Shop team", admin_user_id=owner.id)
    db.add_all([team, member])
    db.flush()
    db.add(TeamMember(user_id=member.id, team_id=team.id))
    db.commit()
    await say(handler, member, "products")
    assert product.name in handler.client.send_text.call_args.args[1]
    await say(handler, member, "2 Soap")
    await say(handler, member, "Joy 08013333333")
    invoice = db.query(Invoice).one()
    assert invoice.issuer_id == owner.id
    assert invoice.created_by_user_id == member.id
    assert invoice.lines[0].product_id == product.id


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "purchase 0 Soap", "purchase -1 Soap", "purchase 1.5 Soap", "purchase 2147483648 Soap",
    "paid sale cash 0 Soap", "paid sale cash 1 NotFound",
    "paid sale crypto 1 Soap", "purchase expense 1 1,,000 2026-12-09",
    "purchase expense 1 1,23 2026-12-09",
])
async def test_invalid_financial_commands_do_not_prepare_or_save_actions(business, command):
    handler, owner, _, db = business
    await say(handler, owner, command)
    assert current_action(owner.phone) is None
    assert db.query(Invoice).count() == db.query(PurchaseOrder).count() == 0


@pytest.mark.asyncio
async def test_fee_change_and_low_wallet_cannot_silently_record_a_sale(business, monkeypatch):
    handler, owner, product, db = business
    await say(handler, owner, "paid sale cash 2 Soap")
    fee = workflows.platform_fee_kobo
    monkeypatch.setattr(workflows, "platform_fee_kobo", lambda *args, **kwargs: 999_999)
    await confirm(handler, owner)
    assert "wallet fee changed" in handler.client.send_text.call_args.args[1]
    monkeypatch.setattr(workflows, "platform_fee_kobo", fee)
    owner.wallet_balance_kobo = 0
    db.commit()
    await confirm(handler, owner)
    assert db.query(Invoice).count() == db.query(StockMovement).count() == 0
    assert product.quantity_in_stock == 10
    assert current_action(owner.phone).result is None


@pytest.mark.asyncio
async def test_receipt_failure_reports_a_saved_sale_not_an_unsaved_action(business, monkeypatch):
    handler, owner, _, db = business
    monkeypatch.setattr(TestPDF, "generate_receipt_pdf", lambda *args: None)
    await say(handler, owner, "paid sale cash 2 Soap")
    await confirm(handler, owner)
    assert db.query(Invoice).one().status == "paid"
    assert "sale is saved; its receipt is still being prepared" in handler.client.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_failed_review_storage_never_writes_and_invalid_review_can_be_cancelled(business, monkeypatch):
    handler, owner, _, db = business
    with monkeypatch.context() as patch:
        patch.setattr(workflows, "save_draft", Mock(side_effect=DraftStorageError("Redis unavailable")))
        with pytest.raises(DraftStorageError):
            await say(handler, owner, "supplier Ada")
    assert db.query(Supplier).count() == 0
    save_draft(workflows.KIND, owner.phone, {"user_id": owner.id}, workflows.TTL)
    await say(handler, owner, "cancel draft")
    assert current_action(owner.phone) is None


@pytest.mark.asyncio
async def test_pending_action_prevents_accidental_receipt_expense(business):
    handler, owner, _, db = business
    await say(handler, owner, "purchase 2 Soap")
    await handler._handle_image_message(owner.phone, {"image_id": "test-receipt", "type": "image"})
    handler.expense_processor.handle.assert_not_awaited()
    assert current_action(owner.phone).result is None
    assert db.query(Invoice).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("photo", [False, True])
async def test_existing_expense_entry_uses_owner_records_with_member_attribution(business, monkeypatch, photo):
    from app.models.team_models import Team, TeamMember

    handler, owner, _, db = business
    member = User(name="Member", phone="+2348012222222", phone_verified=True)
    team = Team(name="Shop team", admin_user_id=owner.id)
    db.add_all([team, member])
    db.flush()
    db.add(TeamMember(user_id=member.id, team_id=team.id))
    db.commit()
    processor = handler.expense_processor
    if photo:
        handler.client.get_media_url = AsyncMock(return_value="https://example.test/receipt")
        handler.client.download_media = AsyncMock(return_value=b"synthetic-receipt")
        processor.ocr_service._upload_receipt = AsyncMock(return_value="https://example.test/receipt")
        processor.ocr_service.ocr_service.parse_receipt = AsyncMock(return_value={"success": True})
        processor.ocr_service._parse_ocr_result = Mock(return_value={
            "amount": 5000, "category": "supplies", "description": "Soap purchase", "merchant": "Ada",
            "date": None, "confidence": "high", "raw_text": "synthetic receipt",
        })
        quota = Mock(return_value=True)
        usage = Mock()
        monkeypatch.setattr("app.services.ocr_service.check_ocr_quota", quota)
        monkeypatch.setattr("app.services.ocr_service.record_ocr_use", usage)
        await processor._handle_photo_receipt(member.id, member.phone, {"image_id": "test"})
        quota.assert_called_once_with(owner.id)
        usage.assert_called_once_with(owner.id)
    else:
        await processor._handle_text_expense(
            member.id, member.phone, {}, {"text": "Expense: 5000 for supplies"},
        )
    invoice = db.query(Invoice).one()
    assert invoice.issuer_id == owner.id
    assert invoice.created_by_user_id == member.id
    assert invoice.invoice_type == "expense"


@pytest.mark.asyncio
async def test_workspace_change_between_review_and_confirmation_cannot_write(business):
    from app.models.team_models import Team, TeamMember

    handler, actor, _, db = business
    await say(handler, actor, "purchase 2 Soap")
    new_owner = User(name="Another shop", phone="+2348015555555", phone_verified=True)
    db.add(new_owner)
    db.flush()
    team = Team(name="Another team", admin_user_id=new_owner.id)
    db.add(team)
    db.flush()
    db.add(TeamMember(user_id=actor.id, team_id=team.id))
    db.commit()
    await confirm(handler, actor)
    assert db.query(PurchaseOrder).count() == 0
    assert current_action(actor.phone).result is None
    assert "business account changed" in handler.client.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_foreign_records_and_changed_workspace_are_rejected(business):
    handler, owner, _, db = business
    other = User(name="Other", phone="+2348012345699", phone_verified=True)
    db.add(other)
    db.flush()
    foreign = PurchaseOrder(user_id=other.id, order_number="PO-FOREIGN")
    db.add(foreign)
    db.commit()
    await say(handler, owner, f"receive {foreign.id}")
    assert current_action(owner.phone) is None
    await say(handler, owner, "purchase 2 Soap")
    draft = current_action(owner.phone)
    draft.owner_id = other.id
    save_draft(workflows.KIND, owner.phone, draft.model_dump(mode="json"), workflows.TTL)
    await say(handler, owner, f"confirm {draft.token}")
    assert db.query(PurchaseOrder).count() == 1
    assert "account changed" in handler.client.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_purchase_does_not_silently_drop_a_product_deactivated_after_review(business):
    handler, owner, product, db = business
    await say(handler, owner, "purchase 2 Soap")
    product.is_active = False
    db.commit()
    await confirm(handler, owner)
    assert db.query(PurchaseOrder).count() == 0
    assert "no longer available" in handler.client.send_text.call_args.args[1]
