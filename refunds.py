"""Refunds of Mollie payments (core contract ``OrderRefundGateway``, used by order returns).

The refund amount arrives in the store currency; Mollie holds the payment in the currency the customer was
charged in, so it is converted with the rate frozen on the payment. The idempotency key of the return makes a
retry of the same refund return the first one instead of refunding twice.
"""

import logging
from decimal import Decimal
from typing import Any, Optional

from app.core.payment import OrderRefundGateway, PaymentResult
from app.plugins.mollie.client import MollieAPIError, MollieClient, mollie_value
from app.plugins.mollie.finalizer import SIMULATED_PAYMENT_PREFIX, STATUS_COMPLETED
from app.plugins.mollie.repository import MolliePaymentRepository

logger = logging.getLogger(__name__)

_NOT_REFUNDABLE = "This Mollie payment can no longer be refunded."


def charged_amount(tx: Any, base_amount: Decimal) -> Decimal:
    """``base_amount`` (store currency) in the currency ``tx`` was charged in; the whole payment is exact."""
    if base_amount == Decimal(str(tx.base_amount)):
        return Decimal(str(tx.amount))
    return base_amount * Decimal(str(tx.exchange_rate or 1))


class MollieRefundGateway(OrderRefundGateway):
    def __init__(self, client: MollieClient, payments: MolliePaymentRepository):
        self._client = client
        self._payments = payments

    def transaction_for_order(self, order_id: int) -> Optional[str]:
        tx = self._payments.get_by_order_id(order_id)
        return tx.payment_id if tx is not None and tx.status == STATUS_COMPLETED and tx.payment_id else None

    def refund(
        self, transaction_id: str, amount: Optional[float] = None, idempotency_key: Optional[str] = None,
    ) -> PaymentResult:
        tx = self._payments.get_by_payment_id(transaction_id)
        if tx is None:
            return PaymentResult(success=False, error_message=_NOT_REFUNDABLE)
        if transaction_id.startswith(SIMULATED_PAYMENT_PREFIX):
            return PaymentResult(success=True, transaction_id=f"sim_re_{idempotency_key or transaction_id}")
        try:
            charged = charged_amount(tx, Decimal(str(amount))) if amount is not None else self._remaining(transaction_id, tx)
            if float(mollie_value(charged, tx.currency)) <= 0:
                return PaymentResult(success=False, error_message="The refund amount is too small.")
            refund = self._client.create_refund(
                transaction_id, charged, tx.currency, "Return", idempotency_key=idempotency_key,
            )
        except MollieAPIError as exc:
            logger.error("Mollie refund of %s failed: %s", transaction_id, exc)
            return PaymentResult(success=False, error_message=str(exc))
        return PaymentResult(success=True, transaction_id=str(refund.get("id") or ""), raw_response=refund)

    def _remaining(self, payment_id: str, tx: Any) -> Decimal:
        """What Mollie still holds of the payment (a Mollie refund always carries an amount)."""
        remaining = (self._client.retrieve_payment(payment_id).get("amountRemaining") or {}).get("value")
        return Decimal(str(remaining if remaining is not None else tx.amount))
