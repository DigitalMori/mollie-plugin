"""Mollie use cases: start a hosted payment, confirm it, place the order.

Security invariants (mirroring Stripe and PayPal):
- every payment belongs to the authenticated user who started it and can never be claimed by another;
- the amount is computed server-side from the cart and charged in the store currency (the core is
  single-currency: there is no presentment conversion), and the result is snapshotted;
- only a paid payment whose amount, currency and reference match the snapshot creates an order
  (``reconciliation``), at most once (``MollieOrderFinalizer``), whether confirm or webhook wins;
- simulated payments exist only when Mollie is not configured and simulation is allowed (DEBUG);
- provider error details are logged, never returned to the client.
"""

import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Protocol

from app.core.delivery_methods import DeliveryMethod
from app.core.exceptions import AuthenticationFailedError, BusinessRuleViolationError, DomainValidationError
from app.plugins.mollie.client import MollieAPIError, MollieClient, mollie_locale, mollie_value
from app.plugins.mollie.errors import MollieCheckoutError, MolliePaymentForbiddenError
from app.plugins.mollie.finalizer import SIMULATED_PAYMENT_PREFIX, MollieOrderFinalizer
from app.plugins.mollie.models import MolliePaymentORM
from app.plugins.mollie.reconciliation import is_payment_authorized, is_payment_pending, verify_paid_payment
from app.plugins.mollie.repository import MolliePaymentRepository
from app.plugins.mollie.schemas import ConfirmMolliePaymentRequest, CreateMolliePaymentRequest
from app.schemas.user import UserInternal
from app.services.checkout import CheckoutQuote
from app.services.checkout.payment_session import SHIPPING_FIELDS

logger = logging.getLogger(__name__)


class ICheckoutQuoter(Protocol):
    def quote(
        self, items: Any, discount_codes: Any = None, user_id: Optional[int] = None,
        delivery_method: DeliveryMethod = DeliveryMethod.SHIPPING,
        shipping_country: Optional[str] = None, billing_country: Optional[str] = None,
        shipping_postal_code: Optional[str] = None,
    ) -> CheckoutQuote: ...


@dataclass(frozen=True)
class Charge:
    """What Mollie is asked to collect: the quoted total in the store currency."""

    amount: Decimal
    currency: str

    def as_dict(self) -> Dict[str, Any]:
        return {"amount": float(self.amount), "currency": self.currency}


class MollieCheckoutService:
    def __init__(
        self,
        client: MollieClient,
        payments: MolliePaymentRepository,
        quoter: ICheckoutQuoter,
        currency: str,
        finalizer: MollieOrderFinalizer,
        store_name: str,
        allow_simulation: bool,
        methods: Optional[List[str]] = None,
        capture_on_shipment: bool = False,
    ):
        self._client = client
        self._payments = payments
        self._quoter = quoter
        self._currency = (currency or "EUR").upper()
        self._finalizer = finalizer
        self._store_name = store_name or "ZenShop"
        self._allow_simulation = allow_simulation
        self._methods = methods
        self._capture_on_shipment = capture_on_shipment

    # ---- create ------------------------------------------------------------------

    def create_payment(
        self, request: CreateMolliePaymentRequest, user: UserInternal, redirect_url: str, webhook_url: Optional[str],
    ) -> Dict[str, Any]:
        """``redirect_url`` receives ``{reference}`` where the customer's return link must carry our token."""
        if not user or not user.id:
            raise AuthenticationFailedError("Authentication required to start a payment.")
        # The destination decides the VAT country and the carrier rate: what is charged must equal the order placed later.
        quote = self._quoter.quote(
            request.items, request.discount_codes, user_id=user.id,
            delivery_method=DeliveryMethod.coerce(request.delivery_method),
            shipping_country=request.shipping_country, billing_country=request.billing_country,
            shipping_postal_code=request.shipping_postal_code,
        )
        charge = Charge(amount=Decimal(str(quote.total)), currency=self._currency)
        if float(mollie_value(charge.amount, charge.currency)) <= 0:
            raise MollieCheckoutError("The order total must be greater than zero to pay online.")

        reference = uuid.uuid4().hex
        payment_id, checkout_url, simulated = self._start_provider_payment(
            charge, request, user, reference, redirect_url.replace("{reference}", reference), webhook_url,
        )
        self._payments.add(MolliePaymentORM(
            reference=reference,
            payment_id=payment_id,
            user_id=user.id,
            amount=float(charge.amount),
            currency=charge.currency,
            base_amount=float(charge.amount),
            base_currency=charge.currency,
            exchange_rate=1.0,
            payment_method="Mollie",
            status="CREATED",
            cart_items=[line.snapshot() for line in quote.lines],
            shipping_info=request.model_dump(mode="json", include=set(SHIPPING_FIELDS)),
            discount_codes=request.discount_codes or [],
            customer_notes=request.customer_notes,
        ))
        self._payments.commit()
        return {
            "reference": reference,
            "url": checkout_url,
            "is_simulated": simulated,
            "environment": "simulation" if simulated else self._client.environment,
            **charge.as_dict(),
        }

    def _start_provider_payment(
        self, charge: Charge, request: CreateMolliePaymentRequest, user: UserInternal, reference: str,
        redirect_url: str, webhook_url: Optional[str],
    ):
        if not self._client.is_configured:
            if not self._allow_simulation:
                raise MollieCheckoutError("Online payments are not configured in the current environment.")
            return f"{SIMULATED_PAYMENT_PREFIX}{reference}", None, True
        params: Dict[str, Any] = {
            "amount": {"currency": charge.currency.upper(), "value": mollie_value(charge.amount, charge.currency)},
            "description": f"{self._store_name} {reference[:8].upper()}"[:255],
            "redirectUrl": redirect_url,
            "metadata": {"reference": reference, "zenshop_user_id": user.id},
        }
        if webhook_url:
            params["webhookUrl"] = webhook_url
        locale = mollie_locale(request.locale)
        if locale:
            params["locale"] = locale
        if self._capture_on_shipment:  # the money is only held; the order's shipment captures it
            params["captureMode"] = "manual"
        if self._methods:
            params["method"] = self._methods
        try:
            data = self._client.create_payment(params, idempotency_key=reference)
        except MollieAPIError as exc:
            logger.error("Mollie payment creation failed: %s (status: %s, details: %s)", exc, exc.status_code, exc.details)
            if exc.status_code == 422 and (exc.details or {}).get("field") == "amount":
                raise MollieCheckoutError("The order total is outside the amount accepted for online payments.")
            raise MollieCheckoutError("Unable to start the payment. Please try again later.")
        checkout_url = ((data.get("_links") or {}).get("checkout") or {}).get("href")
        if not data.get("id") or not checkout_url:
            raise MollieCheckoutError("Invalid response from the payment provider.")
        return data["id"], checkout_url, False

    # ---- confirm -----------------------------------------------------------------

    def confirm_payment(self, request: ConfirmMolliePaymentRequest, user: UserInternal) -> Dict[str, Any]:
        if not user or not user.id:
            raise AuthenticationFailedError("Authentication required to complete the order.")
        tx = self._authorized_payment(request.reference, user)
        already_completed = bool(tx.order_id)

        if tx.status not in ("PAID", "COMPLETED", "AUTHORIZED"):
            simulated = (
                not self._client.is_configured and self._allow_simulation
                and (tx.payment_id or "").startswith(SIMULATED_PAYMENT_PREFIX)
            )
            if simulated:
                self._revalidate(tx, user)
                tx = self._finalizer.record_payment(tx, tx.payment_id)
            else:
                payment = self._retrieve(tx.payment_id)
                if is_payment_pending(payment):
                    # Bank transfer / SEPA: the order is created by the webhook when the money arrives.
                    return {"success": True, "pending": True, "order_number": None, "currency": tx.currency, "amount": tx.amount}
                held = {"authorized": True} if is_payment_authorized(payment) else {}
                tx = self._finalizer.record_payment(tx, verify_paid_payment(payment, tx), payment.get("method"), **held)

        order = self._finalizer.finalize_paid_payment(tx, user)
        simulated = tx.payment_id.startswith(SIMULATED_PAYMENT_PREFIX)
        result = {
            "success": True,
            "order_number": order.order_number,
            "order_id": order.id,
            "transaction_id": tx.payment_id,
            "payment_method": tx.payment_method,
            "amount": tx.amount,
            "currency": tx.currency,
            "environment": "simulation" if simulated else self._client.environment,
            "is_simulated": simulated,
        }
        if already_completed:
            result["idempotent"] = True
        return result

    def _revalidate(self, tx: MolliePaymentORM, user: UserInternal) -> None:
        """Simulated payments charge nothing: re-check stock/discounts as a real capture would."""
        from types import SimpleNamespace
        items = [SimpleNamespace(product_id=i["product_id"], variant_id=i.get("variant_id"),
                                 size_value=i.get("size_value"), quantity=i["quantity"]) for i in tx.cart_items or []]
        try:
            info = tx.shipping_info or {}
            self._quoter.quote(items, tx.discount_codes or None, user_id=user.id,
                               delivery_method=DeliveryMethod.coerce(info.get("delivery_method")),
                               shipping_country=info.get("shipping_country"), billing_country=info.get("billing_country"),
                               shipping_postal_code=info.get("shipping_postal_code"))
        except (DomainValidationError, BusinessRuleViolationError) as exc:
            raise MollieCheckoutError(str(exc)) from exc

    def _authorized_payment(self, reference: str, user: UserInternal) -> MolliePaymentORM:
        tx = self._payments.get_by_reference(reference)
        if not tx:
            raise MollieCheckoutError("Payment not found.")
        if tx.user_id is None or tx.user_id != user.id:
            raise MolliePaymentForbiddenError("Unauthorized access: the payment belongs to another user.")
        return tx

    def _retrieve(self, payment_id: str) -> Dict[str, Any]:
        try:
            return self._client.retrieve_payment(payment_id)
        except MollieAPIError as exc:
            logger.error("Mollie payment lookup failed for %s: %s (status: %s)", payment_id, exc, exc.status_code)
            raise MollieCheckoutError("Unable to verify the payment. Please try again.")
