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


# Methods whose money arrives days after the customer left Mollie: the payment stays "open" until then.
DELAYED_METHODS = frozenset({"banktransfer"})


def is_payment_pending(payment: Dict[str, Any]) -> bool:
    """The customer did everything asked of them and the money is on its way (bank transfer, SEPA debit).

    An ``open`` payment of any other method means the customer came back without paying: not pending.
    """
    status = payment.get("status")
    return status == "pending" or (status == "open" and payment.get("method") in DELAYED_METHODS)


def is_payment_authorized(payment: Dict[str, Any]) -> bool:
    """The customer paid and the money is only held (manual capture): it is taken when the order ships."""
    return payment.get("status") == "authorized" and payment.get("captureMode") == "manual"


def amount_of(payment: Dict[str, Any], key: str) -> Decimal:
    """A Mollie amount object (``amountRefunded``, ``amountChargedBack`` ...) as a Decimal, 0 when absent."""
    try:
        return Decimal(str((payment.get(key) or {}).get("value", "0")))
    except (InvalidOperation, TypeError, AttributeError):
        return Decimal("0")


def verify_paid_payment(payment: Dict[str, Any], tx: Any) -> str:
    """Return the Mollie payment id when ``payment`` pays the snapshot ``tx``; raise otherwise."""
    reference = getattr(tx, "reference", "?")
    if not tx.payment_id or payment.get("id") != tx.payment_id:
        logger.error("Mollie payment id mismatch for %s: got %s", reference, payment.get("id"))
        raise MollieCheckoutError("Invalid response from the payment provider.")
    if payment.get("status") != "paid" and not is_payment_authorized(payment):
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
    if amount_of(payment, "amountRefunded") > 0 or amount_of(payment, "amountChargedBack") > 0:
        raise MollieCheckoutError("The payment was refunded or reversed.")
    return str(payment["id"])
