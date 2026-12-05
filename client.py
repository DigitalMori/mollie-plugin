"""Minimal Mollie REST client (Payments API v2) over httpx.

Mollie expresses amounts as strings with the currency's own number of decimals ("10.00", "1000" for JPY);
``mollie_value`` is the single place where a decimal amount becomes that string. Webhooks carry no signature:
Mollie's security model is that the receiver fetches the payment from the API with its own key, so only the
payment id is ever taken from the request.
"""

import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Mapping, Optional

import httpx

from app.core.currencies import get_currency

logger = logging.getLogger(__name__)

MOLLIE_API_BASE = "https://api.mollie.com/v2"
PAYMENT_ID_RE = re.compile(r"^tr_[A-Za-z0-9]{3,60}$")
# Currencies Mollie charges without decimals (docs.mollie.com/reference/common-data-types#amount-object).
MOLLIE_ZERO_DECIMAL = frozenset({"ISK", "JPY"})
# Store language -> Mollie locale (docs.mollie.com/reference/create-payment#locale); unknown: Mollie auto-detects.
MOLLIE_LOCALES: Mapping[str, str] = {
    "en": "en_GB", "it": "it_IT", "de": "de_DE", "fr": "fr_FR", "es": "es_ES", "nl": "nl_NL", "pt": "pt_PT",
    "pl": "pl_PL", "sv": "sv_SE", "da": "da_DK", "fi": "fi_FI", "nb": "nb_NO", "no": "nb_NO", "hu": "hu_HU",
    "is": "is_IS", "ca": "ca_ES",
}


class MollieAPIError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or {}


def mollie_exponent(currency: str) -> int:
    code = (currency or "").upper()
    return 0 if code in MOLLIE_ZERO_DECIMAL else get_currency(code).minor_units


def mollie_value(amount: Any, currency: str) -> str:
    """Amount string in Mollie's format for ``currency`` (12.5 EUR -> "12.50", 1250 JPY -> "1250")."""
    exponent = mollie_exponent(currency)
    quantum = Decimal(1).scaleb(-exponent)
    return format(Decimal(str(amount)).quantize(quantum, rounding=ROUND_HALF_UP), "f")


def mollie_locale(value: Optional[str]) -> Optional[str]:
    """A Mollie locale for a store language or locale code, or None."""
    if not value:
        return None
    code = value.replace("-", "_")
    if "_" in code:
        language, region = code.split("_", 1)
        return f"{language.lower()}_{region.upper()}" if language.lower() in MOLLIE_LOCALES else None
    return MOLLIE_LOCALES.get(code.lower())


def is_payment_id(value: Any) -> bool:
    return isinstance(value, str) and bool(PAYMENT_ID_RE.match(value))


class MollieClient:
    def __init__(
        self,
        api_key: str = "",
        api_base: str = MOLLIE_API_BASE,
        timeout: float = 15.0,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.api_key = (api_key or "").strip()
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._transport = transport

    @property
    def is_configured(self) -> bool:
        return self.api_key.startswith(("live_", "test_")) and len(self.api_key) > 12

    @property
    def environment(self) -> str:
        return "live" if self.api_key.startswith("live_") else "test"

    def _request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.request(method, f"{self._api_base}{path}", headers=headers, json=body)
        except Exception as exc:
            raise MollieAPIError(f"Network error while calling Mollie: {exc}")
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            details = data if isinstance(data, dict) else {}
            raise MollieAPIError(
                f"Mollie API error (HTTP {response.status_code}): {details.get('detail') or response.text[:200]}",
                status_code=response.status_code, details=details,
            )
        return data if isinstance(data, dict) else {}

    def create_payment(self, params: Mapping[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        return self._request("POST", "/payments", params, idempotency_key=idempotency_key)

    def retrieve_payment(self, payment_id: str) -> Dict[str, Any]:
        if not is_payment_id(payment_id):
            raise MollieAPIError("Invalid Mollie payment id.")
        return self._request("GET", f"/payments/{payment_id}")

    def create_capture(self, payment_id: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Take the whole authorized amount of a payment created with manual capture."""
        if not is_payment_id(payment_id):
            raise MollieAPIError("Invalid Mollie payment id.")
        return self._request("POST", f"/payments/{payment_id}/captures", {}, idempotency_key=idempotency_key)

    def release_authorization(self, payment_id: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Release what is still held of an authorized payment: the customer is never charged."""
        if not is_payment_id(payment_id):
            raise MollieAPIError("Invalid Mollie payment id.")
        return self._request("POST", f"/payments/{payment_id}/release-authorization", {}, idempotency_key=idempotency_key)

    def create_refund(
        self, payment_id: str, amount: Any, currency: str, description: str = "", idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not is_payment_id(payment_id):
            raise MollieAPIError("Invalid Mollie payment id.")
        body: Dict[str, Any] = {"amount": {"currency": currency.upper(), "value": mollie_value(amount, currency)}}
        if description:
            body["description"] = description[:255]
        return self._request("POST", f"/payments/{payment_id}/refunds", body, idempotency_key=idempotency_key)


def mollie_client_from_settings(settings_orm: Any) -> MollieClient:
    """Build a MollieClient from the plugin fields stored in the store ``extra_settings``."""
    from app.core.security import decrypt_field

    extra = getattr(settings_orm, "extra_settings", None) or {}
    return MollieClient(api_key=decrypt_field(extra.get("mollie_api_key", "")) or "")


CAPTURE_ON_SHIPMENT_KEY = "mollie_capture_on_shipment"


def capture_on_shipment_enabled(settings_orm: Any) -> bool:
    """True when the store only authorizes at checkout and captures when the order ships."""
    value = (getattr(settings_orm, "extra_settings", None) or {}).get(CAPTURE_ON_SHIPMENT_KEY)
    return value is True or str(value).strip().lower() in ("1", "true", "on", "yes")


def allowed_methods(settings_orm: Any) -> Optional[List[str]]:
    """The payment methods the merchant restricted checkout to (``mollie_methods``), or None for all enabled ones."""
    extra = getattr(settings_orm, "extra_settings", None) or {}
    raw = str(extra.get("mollie_methods", "") or "")
    methods = [m.strip().lower() for m in raw.split(",") if re.fullmatch(r"[A-Za-z0-9]{2,30}", m.strip())]
    return methods or None
