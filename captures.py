"""Capture of authorized Mollie payments when the order ships, release when it is cancelled.

Core contract ``CapturableGateway``: with "capture on shipment" the payment is created with ``captureMode=manual``
and the money is only held (status ``authorized``). Both calls are idempotent (``Idempotency-Key``): when Mollie
refuses, the payment is read again, so a capture that already happened (``paid``) or a hold that lapsed
(``canceled``/``expired``) is told apart from a real failure.
"""

import logging
from typing import Any, Optional

from app.core.payment import CapturableGateway, PaymentResult
from app.plugins.mollie.client import MollieAPIError, MollieClient
from app.plugins.mollie.finalizer import SIMULATED_PAYMENT_PREFIX, STATUS_AUTHORIZED, STATUS_COMPLETED, STATUS_VOIDED
from app.plugins.mollie.repository import MolliePaymentRepository

logger = logging.getLogger(__name__)

_UNKNOWN = "This Mollie payment is not waiting for a capture."
_UNAVAILABLE = "Mollie could not be reached to confirm the payment. Try again."
_LAPSED = "The authorization expired or was released: the customer has to pay again."
_LAPSED_STATUSES = frozenset({"canceled", "expired", "failed"})


class MollieCaptureGateway(CapturableGateway):
    def __init__(self, client: MollieClient, payments: MolliePaymentRepository):
        self._client = client
        self._payments = payments

    def pending_capture_for_order(self, order_id: int) -> Optional[str]:
        tx = self._payments.get_by_order_id(order_id)
        return tx.payment_id if tx is not None and tx.status == STATUS_AUTHORIZED and tx.payment_id else None

    def capture(self, transaction_id: str, idempotency_key: Optional[str] = None) -> PaymentResult:
        tx = self._held(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_UNKNOWN)
        if transaction_id.startswith(SIMULATED_PAYMENT_PREFIX):
            return self._settled(tx, STATUS_COMPLETED, transaction_id)
        try:
            capture = self._client.create_capture(transaction_id, idempotency_key=idempotency_key)
        except MollieAPIError as exc:
            status = self._status_of(transaction_id)
            if status == "paid":
                return self._settled(tx, STATUS_COMPLETED, transaction_id)  # already captured: nothing left to do
            logger.error("Mollie capture of %s failed: %s", transaction_id, exc)
            return PaymentResult(success=False, error_message=self._reason(status, exc))
        if capture.get("status") == "failed":
            return PaymentResult(success=False, error_message="Mollie could not capture the payment.")
        return self._settled(tx, STATUS_COMPLETED, str(capture.get("id") or transaction_id))

    def void(self, transaction_id: str, idempotency_key: Optional[str] = None) -> PaymentResult:
        tx = self._held(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_UNKNOWN)
        if transaction_id.startswith(SIMULATED_PAYMENT_PREFIX):
            return self._settled(tx, STATUS_VOIDED, transaction_id)
        try:
            self._client.release_authorization(transaction_id, idempotency_key=idempotency_key)
        except MollieAPIError as exc:
            status = self._status_of(transaction_id)
            if status in _LAPSED_STATUSES:
                return self._settled(tx, STATUS_VOIDED, transaction_id)  # released already, or the hold lapsed
            logger.error("Mollie release of %s failed: %s", transaction_id, exc)
            return PaymentResult(success=False, error_message=self._reason(status, exc))
        return self._settled(tx, STATUS_VOIDED, transaction_id)

    # ---- internals ---------------------------------------------------------------------------

    def _held(self, payment_id: str) -> Optional[Any]:
        tx = self._payments.get_by_payment_id(payment_id)
        return tx if tx is not None and tx.status == STATUS_AUTHORIZED else None

    def _status_of(self, payment_id: str) -> Optional[str]:
        try:
            return str(self._client.retrieve_payment(payment_id).get("status") or "").lower() or "unknown"
        except MollieAPIError:
            return None

    @staticmethod
    def _reason(status: Optional[str], exc: MollieAPIError) -> str:
        if status is None:
            return _UNAVAILABLE
        if status in _LAPSED_STATUSES:
            return _LAPSED
        return str(exc)

    def _settled(self, tx: Any, status: str, transaction_id: str) -> PaymentResult:
        tx = self._payments.lock(tx)
        tx.status = status
        self._payments.commit()
        # The refund gateway keys on the payment id, which a capture does not change.
        return PaymentResult(success=True, transaction_id=tx.payment_id or transaction_id)
