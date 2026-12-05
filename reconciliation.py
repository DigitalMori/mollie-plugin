"""Reconciliation of a Mollie payment against the server-side snapshot (pure rules, SRP).

Shared by the browser confirmation and by the webhook: only a payment that is paid, for exactly the
snapshotted amount and currency and carrying this snapshot's reference, settles an order.
"""

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Dict

from app.plugins.mollie.client import mollie_value
from app.plugins.mollie.errors import MollieCheckoutError

logger = logging.getLogger(__name__)


def verify_paid_payment(payment: Dict[str, Any], tx: Any) -> str:
    """Return the Mollie payment id when ``payment`` pays the snapshot ``tx``; raise otherwise."""
    reference = getattr(tx, "reference", "?")
    if not tx.payment_id or payment.get("id") != tx.payment_id:
        logger.error("Mollie payment id mismatch for %s: got %s", reference, payment.get("id"))
        raise MollieCheckoutError("Invalid response from the payment provider.")
    if payment.get("status") != "paid":
        logger.warning("Mollie payment %s not paid (status %s)", payment.get("id"), payment.get("status"))
        raise MollieCheckoutError("The payment has not been completed.")
    bound = (payment.get("metadata") or {}).get("reference")
    if bound != tx.reference:
        logger.error("Mollie payment %s is bound to another checkout (%s vs %s)", payment.get("id"), bound, reference)
        raise MollieCheckoutError("Invalid response from the payment provider.")

    amount = payment.get("amount") or {}
    paid_currency = str(amount.get("currency") or "").upper()
    if paid_currency != (tx.currency or "").upper():
        logger.error("Currency mismatch for Mollie payment %s: paid %s vs expected %s", payment.get("id"), paid_currency, tx.currency)
        raise MollieCheckoutError("Currency reconciliation failed: the currency does not match the expected order.")
    try:
        paid = Decimal(str(amount.get("value")))
    except (InvalidOperation, TypeError):
        raise MollieCheckoutError("Invalid response from the payment provider.")
    if paid != Decimal(mollie_value(tx.amount, tx.currency)):
        logger.error("Amount mismatch for Mollie payment %s: paid %s vs expected %s (%s)", payment.get("id"), paid, tx.amount, tx.currency)
        raise MollieCheckoutError("Amount reconciliation failed: the paid amount does not match the expected order.")
    if payment.get("amountRefunded") or payment.get("amountChargedBack"):
        refunded = Decimal(str((payment.get("amountRefunded") or {}).get("value", "0")))
        charged_back = Decimal(str((payment.get("amountChargedBack") or {}).get("value", "0")))
        if refunded > 0 or charged_back > 0:
            raise MollieCheckoutError("The payment was refunded or reversed.")
    return str(payment["id"])
