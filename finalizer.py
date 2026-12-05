"""Turns a paid Mollie payment into exactly one ZenShop order (shared by confirm and webhook).

Invariants (same as Stripe and PayPal):
- the payment row is locked while the order is created and an existing order (linked to the payment or
  carrying the same Mollie id as payment reference) is reused, so a webhook racing the browser
  confirmation never creates a second order;
- order lines and the charge come exclusively from the snapshot taken when the payment started.
"""

import logging
from typing import Any, Callable, Optional, Protocol

from app.plugins.mollie.errors import MollieCheckoutError
from app.plugins.mollie.methods import method_label
from app.plugins.mollie.models import MolliePaymentORM
from app.schemas.order import CreateOrderPayload
from app.schemas.user import UserInternal
from app.services.checkout.payment_session import (
    base_amount_of,
    delivery_fields,
    order_charge_of,
    order_items_from_snapshot,
)

logger = logging.getLogger(__name__)

STATUS_PAID = "PAID"            # money taken by Mollie, ZenShop order not yet created
STATUS_COMPLETED = "COMPLETED"  # money taken and order created (tx.order_id is set)
SIMULATED_PAYMENT_PREFIX = "sim_tr_"
AMOUNT_TOLERANCE = 0.01


class IOrderPlacement(Protocol):
    """The part of the order controller a payment plugin needs (ISP)."""

    def create_order(self, payload: CreateOrderPayload, current_user: UserInternal, trusted_payment: bool = False) -> Any: ...
    def update_status(self, order_id: int, new_status: str, current_user: Optional[UserInternal] = None) -> Any: ...


class IPaymentStore(Protocol):
    def lock(self, tx: MolliePaymentORM) -> MolliePaymentORM: ...
    def commit(self) -> None: ...


class MollieOrderFinalizer:
    def __init__(
        self,
        payments: IPaymentStore,
        orders: IOrderPlacement,
        order_lookup: Callable[[int], Optional[Any]],
        order_by_payment_reference: Callable[[str], Optional[Any]],
        environment: str,
    ):
        self._payments = payments
        self._orders = orders
        self._order_lookup = order_lookup
        self._order_by_payment_reference = order_by_payment_reference
        self._environment = environment

    def record_payment(self, tx: MolliePaymentORM, payment_id: str, method: Optional[str] = None) -> MolliePaymentORM:
        """Durably note that Mollie took the money (and with which method), before any order is created."""
        tx = self._payments.lock(tx)
        if tx.status != STATUS_COMPLETED:
            tx.status = STATUS_PAID
            tx.payment_id = payment_id
            tx.payment_method = method_label(method)
        self._payments.commit()
        return tx

    def finalize_paid_payment(self, tx: MolliePaymentORM, user: UserInternal) -> Any:
        """Return the order of a paid payment, creating it at most once."""
        tx = self._payments.lock(tx)
        if tx.status not in (STATUS_PAID, STATUS_COMPLETED) or not tx.payment_id:
            raise MollieCheckoutError("The payment has not been completed.")
        existing = self._existing_order(tx)
        if existing is not None:
            self._complete(tx, existing.id)
            return existing
        order = self._place_order(tx, user)
        self._complete(tx, order.id)
        return order

    def _existing_order(self, tx: MolliePaymentORM) -> Optional[Any]:
        if tx.order_id:
            order = self._order_lookup(tx.order_id)
            if order is not None:
                return order
        return self._order_by_payment_reference(tx.payment_id)

    def _complete(self, tx: MolliePaymentORM, order_id: int) -> None:
        tx.status = STATUS_COMPLETED
        tx.order_id = order_id
        self._payments.commit()

    def _place_order(self, tx: MolliePaymentORM, user: UserInternal) -> Any:
        payload = self._order_payload(tx)
        try:
            new_order = self._orders.create_order(payload=payload, current_user=user, trusted_payment=True)
            # SECURITY: processing only when the order total matches what was paid (base currency).
            order_total = float(getattr(new_order, "total_amount", 0.0) or 0.0)
            if abs(order_total - base_amount_of(tx)) <= AMOUNT_TOLERANCE:
                self._orders.update_status(order_id=new_order.id, new_status="processing", current_user=user)
            else:
                logger.error(
                    "Mollie payment %s: paid %s %s (base %s %s) but order %s totals %s. Order left pending for manual review.",
                    tx.payment_id, tx.amount, tx.currency, tx.base_amount, tx.base_currency, new_order.order_number, order_total,
                )
        except Exception as exc:
            logger.error("Internal order registration failed after Mollie payment %s: %s", tx.payment_id, exc, exc_info=True)
            tx.status = "REFUND_PENDING"
            self._payments.commit()
            raise MollieCheckoutError("An error occurred while recording the order.")
        return new_order

    def _order_payload(self, tx: MolliePaymentORM) -> CreateOrderPayload:
        if not tx.cart_items:
            raise MollieCheckoutError("No items linked to the Mollie payment.")
        simulated = tx.payment_id.startswith(SIMULATED_PAYMENT_PREFIX)
        prefix = "[Simulation]" if simulated else f"[Mollie payment: {tx.payment_id} ({self._environment.upper()})]"
        return CreateOrderPayload(
            items=order_items_from_snapshot(tx.cart_items),
            **delivery_fields(tx.shipping_info),
            payment_method=tx.payment_method or "Mollie",
            payment_reference=tx.payment_id,
            discount_codes=tx.discount_codes or None,
            customer_notes=f"{prefix} {tx.customer_notes or ''}".strip(),
            charge=order_charge_of(tx),
        )
