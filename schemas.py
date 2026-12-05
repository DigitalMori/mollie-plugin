"""Request/response models of the Mollie plugin API."""

from typing import List, Optional

from pydantic import BaseModel, Field

from app.core.delivery_methods import DeliveryMethod
from app.schemas.order import CreateOrderItemPayload


class MollieConfigResponse(BaseModel):
    is_configured: bool
    environment: str
    currency: str


class CreateMolliePaymentRequest(BaseModel):
    items: List[CreateOrderItemPayload] = Field(..., min_length=1, max_length=200)
    delivery_method: Optional[DeliveryMethod] = None
    shipping_address: Optional[str] = Field(default=None, max_length=300)
    shipping_city: Optional[str] = Field(default=None, max_length=120)
    shipping_postal_code: Optional[str] = Field(default=None, max_length=30)
    shipping_name: Optional[str] = Field(default=None, max_length=150)
    shipping_phone: Optional[str] = Field(default=None, max_length=40)
    shipping_email: Optional[str] = Field(default=None, max_length=254)
    billing_same_as_shipping: bool = True
    billing_name: Optional[str] = Field(default=None, max_length=150)
    billing_address: Optional[str] = Field(default=None, max_length=300)
    billing_city: Optional[str] = Field(default=None, max_length=120)
    billing_postal_code: Optional[str] = Field(default=None, max_length=30)
    discount_codes: Optional[List[str]] = Field(default=None, max_length=20)
    customer_notes: Optional[str] = Field(default=None, max_length=2000)
    locale: Optional[str] = Field(default=None, max_length=10, pattern=r"^[A-Za-z]{2}([_-][A-Za-z]{2})?$",
                                  description="Language of the Mollie payment page (e.g. it, de_DE)")
    success_path: Optional[str] = Field(default=None, max_length=300)
    cancel_path: Optional[str] = Field(default=None, max_length=300)


class ConfirmMolliePaymentRequest(BaseModel):
    reference: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9]+$")
