"""Mollie plugin domain errors (each declares its HTTP status, see DomainException)."""

from app.core.exceptions import DomainValidationError, PermissionDeniedError


class MollieCheckoutError(DomainValidationError):
    """The checkout cannot proceed (400). Messages are safe to show: provider details are only logged."""


class MolliePaymentForbiddenError(PermissionDeniedError):
    """The payment belongs to another account (403)."""
