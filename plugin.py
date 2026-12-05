from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.core.i18n import N_
from app.core.payment_methods import PaymentMethodRule
from app.core.plugins import BasePlugin
from app.plugins.mollie.models import MolliePaymentORM
from app.plugins.mollie.router import router as mollie_api_router

_CHECKOUT_BUTTON_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "checkout_button.html"
_STOREFRONT_SCRIPTS = ["mollie/templates/checkout_gateway.jinja2", "mollie/templates/checkout_return.jinja2"]


class MolliePlugin(BasePlugin):
    """Mollie: iDEAL, Bancontact, Klarna, SEPA, Satispay, BLIK, EPS, Przelewy24, cards and more, in one integration."""

    id = "mollie"
    name = "Mollie Payments"
    version = "1.0.0"
    description = "Accept the payment methods Europeans actually use (iDEAL, Bancontact, Klarna, SEPA, Satispay, BLIK, EPS, Przelewy24, cards) through Mollie."
    author = "ZenShop Team"
    provides_payment_method = True

    def get_models(self) -> List[Any]:
        return [MolliePaymentORM]

    def get_api_router(self) -> Optional[APIRouter]:
        """Expose the Mollie REST API under /api/v1/plugins/mollie."""
        return mollie_api_router

    def get_checkout_gateway(self) -> Dict[str, Any]:
        """The Mollie button of the storefront checkout (the client flow is registered by checkout_gateway.jinja2)."""
        return {
            "id": self.id,
            "name": "Mollie",
            "slot": "primary",
            "button_html": _CHECKOUT_BUTTON_TEMPLATE_PATH.read_text(encoding="utf-8") if _CHECKOUT_BUTTON_TEMPLATE_PATH.exists() else "",
        }

    def get_storefront_scripts(self) -> List[str]:
        return list(_STOREFRONT_SCRIPTS)

    def get_storefront_hooks(self) -> Dict[str, List[str]]:
        return {"storefront_scripts": list(_STOREFRONT_SCRIPTS)}

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "mollie_api_key",
                "label": N_("Mollie API key"),
                "type": "text",
                "default": "",
                "description": N_("Your Mollie API key (test_... or live_...), from Mollie Dashboard > Developers > API keys. It is stored encrypted."),
            },
            {
                "key": "mollie_methods",
                "label": N_("Allowed payment methods"),
                "type": "text",
                "default": "",
                "description": N_("Optional. Comma-separated Mollie method ids to offer (e.g. ideal,bancontact,klarna). Leave empty to offer every method enabled in your Mollie profile."),
            },
        ]

    def get_payment_method_rules(self) -> List[PaymentMethodRule]:
        """Mollie orders require a verified server-side payment before placement."""
        return [PaymentMethodRule(aliases=("mollie",), match_substring=True, requires_verified_capture=True)]

    def get_refund_gateway(self, session: Session) -> Optional[Any]:
        """Refunds of the orders Mollie took (core contract ``RefundGatewayProvider``); None until configured."""
        from app.plugins.mollie.client import mollie_client_from_settings
        from app.plugins.mollie.refunds import MollieRefundGateway
        from app.plugins.mollie.repository import MolliePaymentRepository
        from app.repositories.settings import SettingsRepository

        client = mollie_client_from_settings(SettingsRepository(session).get_settings())
        return MollieRefundGateway(client, MolliePaymentRepository(session)) if client.is_configured else None

    def on_enable(self, session: Session) -> None:
        pass
