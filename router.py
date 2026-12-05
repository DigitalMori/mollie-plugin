"""FastAPI router of the Mollie plugin: HTTP adapter over the checkout and webhook services."""

import logging
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.core.collaborators import checkout_quote_service_for, order_repository_for
from app.core.config import is_local_host, settings
from app.core.permissions import get_storefront_user
from app.core.rate_limit import InMemoryRateLimiter, checkout_limiter
from app.db.session import get_db
from app.plugins.mollie.checkout import MollieCheckoutService
from app.plugins.mollie.client import MollieAPIError, MollieClient, allowed_methods, capture_on_shipment_enabled, mollie_client_from_settings
from app.plugins.mollie.finalizer import IOrderPlacement, MollieOrderFinalizer
from app.plugins.mollie.repository import MolliePaymentRepository
from app.plugins.mollie.schemas import ConfirmMolliePaymentRequest, CreateMolliePaymentRequest, MollieConfigResponse
from app.plugins.mollie.webhooks import MollieWebhookHandler
from app.repositories.user import UserRepository
from app.routes.order import get_order_controller
from app.schemas.user import UserInternal
from app.services.auth.email_verification import ensure_email_verified
from app.services.purchasing import IPurchasingPolicy, get_purchasing_policy
from app.services.store_settings import IStoreSettingsProvider, get_store_settings_provider
from app.services.user_mapper import UserMapperService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mollie", tags=["Plugin: Mollie"])

MAX_WEBHOOK_BODY_BYTES = 8 * 1024
WEBHOOK_PATH = "/api/v1/plugins/mollie/webhook"
mollie_webhook_limiter = InMemoryRateLimiter(requests_limit=120, window_seconds=60, name="mollie_webhook")


def get_mollie_client(store: IStoreSettingsProvider = Depends(get_store_settings_provider)) -> MollieClient:
    return mollie_client_from_settings(store.get_or_create_settings())


def get_mollie_order_finalizer(
    client: MollieClient = Depends(get_mollie_client),
    db: Session = Depends(get_db),
    order_ctrl: IOrderPlacement = Depends(get_order_controller),
) -> MollieOrderFinalizer:
    orders = order_repository_for(db)
    return MollieOrderFinalizer(
        payments=MolliePaymentRepository(db),
        orders=order_ctrl,
        order_lookup=orders.get,
        order_by_payment_reference=orders.find_by_payment_reference,
        environment=client.environment,
    )


def get_mollie_checkout_service(
    client: MollieClient = Depends(get_mollie_client),
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
    db: Session = Depends(get_db),
    finalizer: MollieOrderFinalizer = Depends(get_mollie_order_finalizer),
) -> MollieCheckoutService:
    store_settings = store.get_or_create_settings()
    return MollieCheckoutService(
        client=client,
        payments=MolliePaymentRepository(db),
        quoter=checkout_quote_service_for(db, store),
        currency=getattr(store_settings, "currency", None) or "EUR",
        finalizer=finalizer,
        store_name=getattr(store_settings, "store_name", "") or "ZenShop",
        allow_simulation=bool(settings.DEBUG),
        methods=allowed_methods(store_settings),
        capture_on_shipment=capture_on_shipment_enabled(store_settings),
    )


def get_mollie_webhook_handler(
    client: MollieClient = Depends(get_mollie_client),
    db: Session = Depends(get_db),
    finalizer: MollieOrderFinalizer = Depends(get_mollie_order_finalizer),
) -> MollieWebhookHandler:
    users = UserRepository(db)

    def load_user(user_id: int) -> Optional[UserInternal]:
        user = users.get(user_id)
        return UserMapperService.orm_to_internal(user) if user else None

    return MollieWebhookHandler(client=client, payments=MolliePaymentRepository(db), finalizer=finalizer, user_loader=load_user)


def _same_origin_url(request: Request, candidate: Optional[str], default_path: str) -> str:
    """Path/query of the candidate on the trusted store origin (prevents open redirects)."""
    from app.core.security import get_safe_base_url

    base = get_safe_base_url(request).rstrip("/")
    path = default_path
    if candidate and isinstance(candidate, str):
        parts = urlsplit(candidate.strip())
        if parts.path.startswith("/") and not parts.path.startswith("//"):
            path = parts.path + (f"?{parts.query}" if parts.query else "")
    return f"{base}{path}"


def _webhook_url(request: Request) -> Optional[str]:
    """Mollie must reach the webhook from the internet: a local store has none (the browser return settles it)."""
    from app.core.security import get_safe_base_url

    base = get_safe_base_url(request).rstrip("/")
    return None if is_local_host(urlsplit(base).hostname) else f"{base}{WEBHOOK_PATH}"


@router.get("/config", response_model=MollieConfigResponse, summary="Public Mollie configuration")
def get_mollie_config(
    store: IStoreSettingsProvider = Depends(get_store_settings_provider),
    client: MollieClient = Depends(get_mollie_client),
) -> MollieConfigResponse:
    return MollieConfigResponse(
        is_configured=client.is_configured,
        environment=client.environment,
        currency=store.get_or_create_settings().currency or "EUR",
    )


@router.post("/create-payment", summary="Start a Mollie payment (iDEAL, Bancontact, Klarna, SEPA, cards ...)",
             dependencies=[Depends(checkout_limiter)])
def create_mollie_payment(
    request: Request,
    payload: CreateMolliePaymentRequest,
    checkout: MollieCheckoutService = Depends(get_mollie_checkout_service),
    current_user: UserInternal = Depends(get_storefront_user),
    purchasing_policy: IPurchasingPolicy = Depends(get_purchasing_policy),
) -> Dict[str, Any]:
    purchasing_policy.assert_purchases_enabled()
    ensure_email_verified(current_user)
    success = _same_origin_url(request, payload.success_path, "/checkout")
    separator = "&" if "?" in success else "?"
    # ``{reference}`` is replaced by the service with the token it generates for this payment.
    return checkout.create_payment(
        payload, current_user,
        redirect_url=f"{success}{separator}mollie_return=1&ref={{reference}}",
        webhook_url=_webhook_url(request),
    )


@router.post("/confirm", summary="Verify a paid Mollie payment and place the order",
             dependencies=[Depends(checkout_limiter)])
def confirm_mollie_payment(
    payload: ConfirmMolliePaymentRequest,
    current_user: UserInternal = Depends(get_storefront_user),
    checkout: MollieCheckoutService = Depends(get_mollie_checkout_service),
    purchasing_policy: IPurchasingPolicy = Depends(get_purchasing_policy),
) -> Dict[str, Any]:
    purchasing_policy.assert_purchases_enabled()
    return checkout.confirm_payment(payload, current_user)


@router.post("/webhook", summary="Receive Mollie payment status notifications", dependencies=[Depends(mollie_webhook_limiter)])
async def handle_mollie_webhook(
    request: Request,
    handler: MollieWebhookHandler = Depends(get_mollie_webhook_handler),
) -> Response:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Webhook payload exceeds maximum allowed size.")
    raw_body = await request.body()
    if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Webhook payload exceeds maximum allowed size.")
    payment_id = (parse_qs(raw_body.decode("utf-8", "ignore")).get("id") or [""])[0]
    try:
        handler.handle(payment_id)
    except MollieAPIError as exc:
        logger.warning("Mollie webhook could not verify payment %s: %s", payment_id, exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Unable to verify the payment right now.")
    return Response(status_code=status.HTTP_200_OK)
