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
STATUS_AUTHORIZED = "AUTHORIZED"  # money held (manual capture), order created: captured when it ships
STATUS_VOIDED = "VOIDED"          # the authorization was released (order cancelled): the customer was never charged
STATUS_REFUNDED = "REFUNDED"    # every cent given back
STATUS_DISPUTED = "DISPUTED"    # chargeback opened before any order existed: it must never get one
# Order statuses whose goods have not left the store yet: a refund/chargeback can still stop fulfilment.
UNFULFILLED_ORDER_STATUSES = frozenset({"pending", "processing"})
# Orders a return already refunded or cancelled: a refund event of the provider has nothing left to change.
REFUND_RECORDED_ORDER_STATUSES = frozenset({"refunded", "partially_refunded", "cancelled"})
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

    def record_payment(
        self, tx: MolliePaymentORM, payment_id: str, method: Optional[str] = None, authorized: bool = False,
    ) -> MolliePaymentORM:
        """Durably note that Mollie took (or, ``authorized``, holds) the money, before any order is created."""
        tx = self._payments.lock(tx)
        if tx.status != STATUS_COMPLETED and not (tx.status == STATUS_AUTHORIZED and tx.order_id):
            tx.status = STATUS_AUTHORIZED if authorized else STATUS_PAID
            tx.payment_id = payment_id
            tx.payment_method = method_label(method)
        self._payments.commit()
        return tx

    def finalize_paid_payment(self, tx: MolliePaymentORM, user: UserInternal) -> Any:
        """Return the order of a paid payment, creating it at most once."""
        tx = self._payments.lock(tx)
        if tx.status not in (STATUS_PAID, STATUS_COMPLETED, STATUS_AUTHORIZED) or not tx.payment_id:
            raise MollieCheckoutError("The payment has not been completed.")
        existing = self._existing_order(tx)
        if existing is not None:
            self._complete(tx, existing.id)
            return existing
        order = self._place_order(tx, user)
        self._complete(tx, order.id)
        return order

    # ---- after-payment events (refunds and chargebacks, made in Mollie or through ZenShop) --------------

    def payment_refunded(self, tx: MolliePaymentORM, fully: bool) -> None:
        """Mollie returned money of a payment: a fully refunded one stops the fulfilment of its unshipped order.

        A partial refund is the normal outcome of a return recorded in ZenShop (which moves the order itself).
        """
        tx = self._payments.lock(tx)
        if not fully:
            logger.warning("Mollie payment %s (order %s) was partially refunded.", tx.payment_id, tx.order_id)
            self._payments.commit()
            return
        tx.status = STATUS_REFUNDED
        self._payments.commit()
        self._hold_order(tx, "cancelled", "fully refunded")

    def payment_disputed(self, tx: MolliePaymentORM) -> None:
        """A chargeback: an unshipped order goes back to pending, and a payment without order never gets one."""
        tx = self._payments.lock(tx)
        if not tx.order_id and tx.status != STATUS_COMPLETED:
            tx.status = STATUS_DISPUTED
        self._payments.commit()
        self._hold_order(tx, "pending", "charged back")

    def _hold_order(self, tx: MolliePaymentORM, new_status: str, reason: str) -> None:
        order = self._order_lookup(tx.order_id) if tx.order_id else None
        if order is None:
            logger.critical("Mollie payment %s was %s; no ZenShop order is linked.", tx.payment_id, reason)
            return
        label = getattr(order, "order_number", order.id)
        current = str(getattr(order, "status", "") or "").lower()
        if new_status == "cancelled" and current in REFUND_RECORDED_ORDER_STATUSES:
            logger.info("Mollie payment %s was %s: order %s is already '%s' (refund made through ZenShop).", tx.payment_id, reason, label, current)
            return
        if current not in UNFULFILLED_ORDER_STATUSES:
            logger.critical(
                "Mollie payment %s was %s but order %s is already '%s'. Manual review required.",
                tx.payment_id, reason, label, current,
            )
            return
        if current != new_status:
            try:
                self._orders.update_status(order_id=order.id, new_status=new_status)
            except Exception as exc:
                logger.critical(
                    "Mollie payment %s was %s; moving order %s to '%s' FAILED: %s. Manual review required.",
                    tx.payment_id, reason, label, new_status, exc, exc_info=True,
                )
                return
        logger.critical("Mollie payment %s was %s: order %s set to '%s'.", tx.payment_id, reason, label, new_status)

    def _existing_order(self, tx: MolliePaymentORM) -> Optional[Any]:
        if tx.order_id:
            order = self._order_lookup(tx.order_id)
            if order is not None:
                return order
        return self._order_by_payment_reference(tx.payment_id)

    def _complete(self, tx: MolliePaymentORM, order_id: int) -> None:
        if tx.status != STATUS_AUTHORIZED:  # a held payment stays so until the order ships and it is captured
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
