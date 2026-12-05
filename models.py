"""Mollie payments: immutable snapshot of what is charged and of the order to create."""

from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Integer, String, Text

from app.core.utils import utc_now
from app.db.base import Base
from sqlalchemy.orm import relationship


class MolliePaymentORM(Base):
    __tablename__ = "mollie_payments"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    # Our own unguessable token: Mollie's redirect URL cannot carry the payment id (it does not exist yet).
    reference = Column(String(64), unique=True, nullable=False, index=True)
    payment_id = Column(String(64), unique=True, nullable=True, index=True)  # Mollie "tr_..."
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    # What Mollie charges (customer presentment currency) ...
    amount = Column(Float, nullable=False)
    currency = Column(String(3), nullable=False)
    # ... and the authoritative store-currency total it was converted from.
    base_amount = Column(Float, nullable=False)
    base_currency = Column(String(3), nullable=False)
    exchange_rate = Column(Float, nullable=False, default=1.0)
    payment_method = Column(String(80), nullable=False, default="Mollie")  # "Mollie" / "Mollie · iDEAL"
    status = Column(String(30), nullable=False, default="CREATED")  # CREATED, PAID, COMPLETED, EXPIRED, REFUND_PENDING
    cart_items = Column(JSON, nullable=False, default=list)
    shipping_info = Column(JSON, nullable=True, default=dict)
    discount_codes = Column(JSON, nullable=True, default=list)
    customer_notes = Column(Text, nullable=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    user = relationship("UserORM", backref="mollie_payments")
    order = relationship("OrderORM", backref="mollie_payments")

    @property
    def session_id(self) -> str:
        """The key the finalizer and logs identify this payment by."""
        return self.reference
