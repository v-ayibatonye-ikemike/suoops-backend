from decimal import Decimal

from app.db.session import SessionLocal
from app.models.models import Customer, Invoice, User
from app.services.analytics_service import calculate_customer_insights


def test_customer_search_reaches_beyond_first_hundred_and_preserves_scope():
    with SessionLocal() as db:
        owner = User(name="Owner", phone="+2348012345678")
        other = User(name="Other", phone="+2348012345679")
        db.add_all([owner, other])
        db.flush()
        for index in range(125):
            customer = Customer(name=f"Buyer {index:03}", email=f"buyer{index}@example.test")
            db.add(customer)
            db.flush()
            db.add(Invoice(
                issuer_id=owner.id, customer_id=customer.id, invoice_id=f"INV-{index}",
                amount=Decimal(125 - index), invoice_type="revenue", status="paid",
            ))
        private = Customer(name="Private buyer", email="private@example.test")
        db.add(private)
        db.flush()
        db.add(Invoice(
            issuer_id=other.id, customer_id=private.id, invoice_id="INV-OTHER",
            amount=Decimal(999), invoice_type="revenue", status="paid",
        ))
        db.commit()
        first = calculate_customer_insights(db, owner.id, 100)
        assert first["total_customers"] == 125
        assert first["has_more"] is True
        last = calculate_customer_insights(db, owner.id, 100, offset=100)
        assert len(last["customers"]) == 25
        assert last["has_more"] is False
        assert not {c["id"] for c in first["customers"]} & {c["id"] for c in last["customers"]}
        found = calculate_customer_insights(db, owner.id, search="BUYER124@")
        assert found["customers"][0]["name"] == "Buyer 124"
        assert found["customers"][0]["email"] == "buyer124@example.test"
        assert calculate_customer_insights(db, owner.id, search="private")["customers"] == []
        assert calculate_customer_insights(db, owner.id, search="%")["customers"] == []
