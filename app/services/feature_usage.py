"""Cheap per-business feature usage facts for the dashboard "What's next" suggestions.

Everything is computed in one SELECT of scalar COUNT/EXISTS subqueries against the
data owner's records, so the endpoint stays fast and avoids N+1 queries.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.models.ai_models import AICollectionDraft
from app.models.group_order_models import GroupOrder
from app.models.hotel_models import StayGuestRegister, StayRoom, StayUnitSettings
from app.models.inventory_models import Product
from app.models.job_models import JobCard, Quote
from app.models.models import Invoice, InvoicePayment, StorefrontRequest, StorefrontReview, User
from app.models.ops_models import BoardCard, DeliveryCash, DispatchMerchant
from app.models.repeat_models import RepeatOrder
from app.models.stay_models import StayCalendarSource
from app.models.tax_models import TaxProfile
from app.models.team_models import Team, TeamMember
from app.models.ticket_models import TicketEvent

UNPAID_STATUSES = ("pending", "awaiting_confirmation")


def _count(model: Any, *conditions: Any):
    return select(func.count()).select_from(model).where(*conditions).scalar_subquery()


def _exists(model: Any, *conditions: Any):
    return exists().select_from(model).where(*conditions)


def get_feature_usage(db: Session, owner_id: int, viewer_id: int | None = None) -> dict[str, Any] | None:
    """Return usage facts for the business owned by ``owner_id`` (None if the user is missing).

    ``viewer_id`` is the signed-in user; WhatsApp is linked per person, so team members get their own status.
    """
    user = db.get(User, owner_id)
    viewer = user if viewer_id in (None, owner_id) else db.get(User, viewer_id)
    if user is None or viewer is None:
        return None

    revenue = (Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
    unpaid = (*revenue, Invoice.status.in_(UNPAID_STATUSES))
    now = dt.datetime.now(dt.timezone.utc)
    active_product = (Product.user_id == owner_id, Product.is_active.is_(True))
    payment = (InvoicePayment.issuer_id == owner_id,)
    order = (StorefrontRequest.user_id == owner_id,)

    row = db.execute(
        select(
            _count(Invoice, *revenue).label("invoices_count"),
            _count(Invoice, *revenue, Invoice.status == "paid").label("paid_invoices_count"),
            _count(Invoice, *unpaid).label("unpaid_invoices_count"),
            _count(Invoice, *unpaid, Invoice.due_date.isnot(None), Invoice.due_date < now).label(
                "overdue_invoices_count"
            ),
            _exists(Invoice, *revenue, Invoice.channel == "quick_sale").label("has_quick_sale"),
            _exists(Invoice, *revenue, Invoice.channel == "whatsapp").label("has_whatsapp_invoice"),
            _count(Invoice, Invoice.issuer_id == owner_id, Invoice.invoice_type == "expense").label("expenses_count"),
            _exists(
                Invoice,
                Invoice.issuer_id == owner_id,
                Invoice.invoice_type == "expense",
                Invoice.cost_for_invoice_id.isnot(None),
            ).label("has_order_costs"),
            _count(Product, *active_product).label("products_count"),
            _count(Product, *active_product, Product.image_url.isnot(None), Product.image_url != "").label(
                "products_with_photo_count"
            ),
            _exists(Product, *active_product, Product.fulfilment_type == "service").label("has_bookable_services"),
            _exists(Product, *active_product, Product.fulfilment_type == "stay").label("has_stays"),
            _exists(
                Product, *active_product, Product.fulfilment_type == "service", Product.rebook_after_weeks.isnot(None),
            ).label("has_rebook_nudges"),
            _exists(StayCalendarSource, StayCalendarSource.user_id == owner_id).label("has_calendar_sync"),
            _exists(
                Product, *active_product,
                or_(Product.option_groups.isnot(None), Product.checkout_questions.isnot(None)),
            ).label("has_item_options"),
            _exists(Product, *active_product, Product.allow_repeat.is_(True)).label("has_repeat_items"),
            _exists(RepeatOrder, RepeatOrder.user_id == owner_id).label("has_repeat_orders"),
            _exists(StayRoom, StayRoom.user_id == owner_id, StayRoom.is_active.is_(True)).label("has_rooms"),
            _exists(StayGuestRegister, StayGuestRegister.user_id == owner_id).label("has_guest_register"),
            _exists(StayUnitSettings, StayUnitSettings.user_id == owner_id).label("has_stay_settings"),
            _count(StorefrontRequest, *order).label("storefront_orders_count"),
            _exists(StorefrontRequest, *order, StorefrontRequest.source == "seller").label("has_logged_order"),
            _exists(StorefrontRequest, *order, StorefrontRequest.rider_token.isnot(None)).label("has_rider_link"),
            _exists(GroupOrder, GroupOrder.user_id == owner_id).label("has_group_order"),
            _exists(BoardCard, BoardCard.user_id == owner_id).label("has_board_card"),
            _exists(DeliveryCash, DeliveryCash.user_id == owner_id, DeliveryCash.cod_amount.isnot(None)).label(
                "has_cod"
            ),
            _exists(DispatchMerchant, DispatchMerchant.user_id == owner_id).label("has_dispatch_merchant"),
            _exists(TicketEvent, TicketEvent.user_id == owner_id).label("has_ticket_event"),
            _exists(InvoicePayment, *payment, InvoicePayment.source_hash.is_(None)).label("has_part_payment"),
            _exists(InvoicePayment, *payment, InvoicePayment.source_hash.isnot(None)).label("has_bank_match"),
            _exists(StorefrontReview, StorefrontReview.user_id == owner_id).label("has_reviews"),
            _exists(JobCard, JobCard.user_id == owner_id).label("has_job_cards"),
            _exists(Quote, Quote.user_id == owner_id).label("has_quotes"),
            _exists(Quote, Quote.user_id == owner_id, Quote.status == "approved").label("has_approved_quote"),
            _exists(
                AICollectionDraft, AICollectionDraft.data_owner_id == owner_id, AICollectionDraft.sent_at.isnot(None)
            ).label("has_sent_reminder"),
            _exists(
                TaxProfile,
                TaxProfile.user_id == owner_id,
                or_(
                    and_(TaxProfile.tin.isnot(None), TaxProfile.tin != ""),
                    TaxProfile.annual_turnover > 0,
                    TaxProfile.vat_registered.is_(True),
                ),
            ).label("tax_profile_set"),
            select(func.count(TeamMember.id))
            .join(Team, Team.id == TeamMember.team_id)
            .where(Team.admin_user_id == owner_id)
            .scalar_subquery()
            .label("team_members_count"),
        )
    ).one()

    usage = {
        key: (bool(value) if key.startswith("has_") or key.endswith("_set") else int(value or 0))
        for key, value in row._mapping.items()
    }
    usage.update(
        has_store=bool(user.storefront_visible),
        online_payments_enabled=bool(user.online_payments_active),
        has_logo=bool(user.logo_url),
        whatsapp_connected=bool(viewer.phone_verified and viewer.phone),
        bank_details_set=bool(user.bank_name and user.account_number and user.account_name),
        has_booking_policy=bool((user.cancellation_policy or "").strip()),
        business_niche=user.business_niche,
        business_niche_set=user.business_niche_confirmed_at is not None,
        menu_tools=user.menu_tools or None,
    )
    return usage
