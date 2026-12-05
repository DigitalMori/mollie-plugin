"""Mollie webhooks: settle paid payments exactly like the browser confirmation does.

Mollie sends only ``id=tr_...`` and no signature. The id is never trusted: the payment is fetched from the
API with the store's own key and reconciled against the snapshot, so a forged call can at worst trigger a
harmless lookup.
"""

import logging
from typing import Any, Callable, Dict, Optional

from app.plugins.mollie.client import MollieAPIError, MollieClient, is_payment_id
from app.plugins.mollie.errors import MollieCheckoutError
from app.plugins.mollie.finalizer import MollieOrderFinalizer
from app.plugins.mollie.reconciliation import verify_paid_payment
from app.plugins.mollie.repository import MolliePaymentRepository
from app.schemas.user import UserInternal

logger = logging.getLogger(__name__)

FAILED_STATUSES = {"expired": "EXPIRED", "failed": "FAILED", "canceled": "CANCELED"}


class MollieWebhookHandler:
    def __init__(
        self,
        client: MollieClient,
        payments: MolliePaymentRepository,
        finalizer: MollieOrderFinalizer,
        user_loader: Callable[[int], Optional[UserInternal]],
    ):
        self._client = client
        self._payments = payments
        self._finalizer = finalizer
        self._user_loader = user_loader

    def handle(self, payment_id: str) -> Dict[str, Any]:
        """Settle idempotently. Raises ``MollieAPIError`` when Mollie cannot be reached (the caller answers 5xx so Mollie retries)."""
        if not is_payment_id(payment_id):
            return {"status": "ignored"}
        tx = self._payments.get_by_payment_id(payment_id)
        if tx is None:
            logger.warning("Mollie webhook for unknown payment %s", payment_id)
            return {"status": "ignored"}
        if tx.order_id:
            return {"status": "success"}  # already settled
        payment = self._client.retrieve_payment(payment_id)
        status = payment.get("status")
        if status == "paid":
            self._settle(tx, payment)
        elif status in FAILED_STATUSES and tx.status == "CREATED":
            tx.status = FAILED_STATUSES[status]
            self._payments.commit()
        return {"status": "success", "payment_status": status}

    def _settle(self, tx: Any, payment: Dict[str, Any]) -> None:
        try:
            verified = verify_paid_payment(payment, tx)
        except MollieCheckoutError:
            logger.error("Mollie webhook rejected for payment %s: it does not match the snapshot.", tx.payment_id)
            return
        tx = self._finalizer.record_payment(tx, verified, payment.get("method"))
        user = self._user_loader(tx.user_id) if tx.user_id else None
        if user is None:
            logger.error("Mollie payment %s is paid but its owner cannot be resolved; order left for manual review.", tx.payment_id)
            return
        try:
            self._finalizer.finalize_paid_payment(tx, user)
        except MollieCheckoutError:
            logger.error("Mollie payment %s is paid but the order could not be created yet.", tx.payment_id)
