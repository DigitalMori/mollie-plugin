"""Human labels of Mollie payment methods, shown on the order (``Mollie · iDEAL``)."""

from typing import Optional

METHOD_LABELS = {
    "ideal": "iDEAL", "bancontact": "Bancontact", "creditcard": "Card", "applepay": "Apple Pay", "paypal": "PayPal",
    "klarna": "Klarna", "klarnapaylater": "Klarna Pay Later", "klarnasliceit": "Klarna Slice it", "banktransfer": "Bank transfer",
    "directdebit": "SEPA Direct Debit", "eps": "EPS", "przelewy24": "Przelewy24", "blik": "BLIK", "satispay": "Satispay",
    "twint": "TWINT", "trustly": "Trustly", "kbc": "KBC/CBC", "belfius": "Belfius", "mbway": "MB WAY", "multibanco": "Multibanco",
    "riverty": "Riverty", "in3": "in3", "billie": "Billie", "payconiq": "Payconiq", "mybank": "MyBank", "swish": "Swish",
    "vipps": "Vipps", "mobilepay": "MobilePay", "paybybank": "Pay by Bank", "bizum": "Bizum",
}
PREFIX = "Mollie"


def method_label(method: Optional[str]) -> str:
    """``Mollie · iDEAL`` for a known/unknown method id, plain ``Mollie`` when Mollie did not say."""
    code = (method or "").strip().lower()
    if not code or not code.isalnum():
        return PREFIX
    return f"{PREFIX} · {METHOD_LABELS.get(code, code.title())}"
