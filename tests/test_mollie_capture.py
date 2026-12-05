"""Mollie manual capture: hold at checkout, capture when the order ships, release when it is cancelled."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.plugins.mollie.captures import MollieCaptureGateway
from app.plugins.mollie.checkout import MollieCheckoutService
from app.plugins.mollie.client import MollieClient, capture_on_shipment_enabled
from app.plugins.mollie.errors import MollieCheckoutError
from app.plugins.mollie.finalizer import MollieOrderFinalizer
from app.plugins.mollie.reconciliation import is_payment_authorized, verify_paid_payment
from app.plugins.mollie.webhooks import MollieWebhookHandler

KEY = "test_" + "a" * 30
PAYMENT_ID = "tr_abc123"


def _tx(**overrides):
    values = dict(id=1, payment_id=PAYMENT_ID, order_id=5, status="AUTHORIZED", amount=10.0, currency="EUR",
                  base_amount=10.0, base_currency="EUR", exchange_rate=1.0, reference="ref", user_id=7)
    values.update(overrides)
    return SimpleNamespace(**values)


def _payment(status="authorized", capture_mode="manual", **extra):
    return {"id": PAYMENT_ID, "status": status, "captureMode": capture_mode, "method": "creditcard",
            "amount": {"currency": "EUR", "value": "10.00"}, "metadata": {"reference": "ref"}, **extra}


# ---- reconciliation ------------------------------------------------------------------------------------------

def test_an_authorized_manual_capture_payment_settles_the_snapshot_and_nothing_else_does():
    assert is_payment_authorized(_payment())
    assert verify_paid_payment(_payment(), _tx(order_id=None)) == PAYMENT_ID
    assert not is_payment_authorized(_payment(capture_mode="automatic"))  # never accept a hold we did not ask for
    for payment in (_payment(capture_mode="automatic"), _payment(status="open"), _payment(status="expired")):
        with pytest.raises(MollieCheckoutError):
            verify_paid_payment(payment, _tx(order_id=None))
    wrong = _payment(amount={"currency": "EUR", "value": "9.00"})
    with pytest.raises(MollieCheckoutError):
        verify_paid_payment(wrong, _tx(order_id=None))


# ---- checkout --------------------------------------------------------------------------------------------------

def _service(capture, payment=None):
    client = MagicMock(is_configured=True, environment="test")
    client.create_payment.return_value = {"id": PAYMENT_ID, "_links": {"checkout": {"href": "https://pay.example"}}}
    client.retrieve_payment.return_value = payment or _payment()
    finalizer = MagicMock()
    service = MollieCheckoutService(client, MagicMock(), MagicMock(), "EUR", finalizer, "Shop", False, capture_on_shipment=capture)
    return service, client, finalizer


def test_the_payment_asks_for_manual_capture_only_when_the_store_chose_it():
    request = SimpleNamespace(locale=None)
    for capture in (True, False):
        service, client, _ = _service(capture)
        service._start_provider_payment(SimpleNamespace(amount=10, currency="EUR"), request, SimpleNamespace(id=1), "r" * 32, "https://s/ok", None)
        params = client.create_payment.call_args.args[0]
        assert ("captureMode" in params) is capture and params.get("captureMode", "manual") == "manual"


def test_the_setting_reads_booleans_and_text():
    on = SimpleNamespace(extra_settings={"mollie_capture_on_shipment": "true"})
    assert capture_on_shipment_enabled(on) and capture_on_shipment_enabled(SimpleNamespace(extra_settings={"mollie_capture_on_shipment": True}))
    assert not capture_on_shipment_enabled(SimpleNamespace(extra_settings={})) and not capture_on_shipment_enabled(SimpleNamespace(extra_settings=None))


def test_confirm_of_a_held_payment_records_it_as_authorized_and_places_the_order():
    from app.plugins.mollie.schemas import ConfirmMolliePaymentRequest
    tx = _tx(order_id=None, status="CREATED")
    service, _, finalizer = _service(True)
    service._payments = MagicMock(get_by_reference=MagicMock(return_value=tx))
    finalizer.record_payment.side_effect = lambda t, pid, method=None, **kw: SimpleNamespace(**{**vars(t), "payment_id": pid, "payment_method": "Mollie"})
    finalizer.finalize_paid_payment.return_value = SimpleNamespace(id=5, order_number="ZS-5")
    service.confirm_payment(ConfirmMolliePaymentRequest(reference="r" * 32), SimpleNamespace(id=7))
    assert finalizer.record_payment.call_args.kwargs == {"authorized": True}
    finalizer.finalize_paid_payment.assert_called_once()


# ---- finalizer ------------------------------------------------------------------------------------------------

def _finalizer():
    payments = MagicMock()
    payments.lock.side_effect = lambda t: t
    finalizer = MollieOrderFinalizer.__new__(MollieOrderFinalizer)
    finalizer._payments = payments
    return finalizer


def test_a_held_payment_stays_authorized_after_its_order_is_created():
    finalizer, tx = _finalizer(), _tx(order_id=None, status="CREATED", payment_id=None)
    finalizer.record_payment(tx, PAYMENT_ID, "creditcard", authorized=True)
    assert tx.status == "AUTHORIZED" and tx.payment_id == PAYMENT_ID
    finalizer._complete(tx, 5)
    assert tx.status == "AUTHORIZED" and tx.order_id == 5
    finalizer.record_payment(tx, PAYMENT_ID, "creditcard")  # a later notification never turns a hold into a taken payment
    assert tx.status == "AUTHORIZED"


def test_a_payment_taken_at_once_still_completes():
    finalizer, tx = _finalizer(), _tx(order_id=None, status="CREATED", payment_id=None)
    finalizer.record_payment(tx, PAYMENT_ID, "ideal")
    assert tx.status == "PAID"
    finalizer._complete(tx, 5)
    assert tx.status == "COMPLETED"


# ---- webhook ---------------------------------------------------------------------------------------------------

def test_the_webhook_creates_the_order_of_a_held_payment_as_authorized():
    tx = _tx(order_id=None, status="CREATED")
    payments, finalizer, client = MagicMock(get_by_payment_id=MagicMock(return_value=tx)), MagicMock(), MagicMock()
    client.retrieve_payment.return_value = _payment()
    finalizer.record_payment.side_effect = lambda t, pid, method=None, **kw: t
    MollieWebhookHandler(client, payments, finalizer, lambda _id: SimpleNamespace(id=7)).handle(PAYMENT_ID)
    assert finalizer.record_payment.call_args.kwargs == {"authorized": True}
    finalizer.finalize_paid_payment.assert_called_once()


# ---- gateway ---------------------------------------------------------------------------------------------------

class _Payments:
    def __init__(self, tx):
        self.tx = tx

    def get_by_payment_id(self, payment_id):
        return self.tx if self.tx and self.tx.payment_id == payment_id else None

    def get_by_order_id(self, order_id):
        return self.tx if self.tx and self.tx.order_id == order_id else None

    def lock(self, tx):
        return tx

    def commit(self):
        pass


def _gateway(tx, routes):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.headers).get("idempotency-key")))
        status, body = routes.get((request.method, request.url.path), (201, {}))
        return httpx.Response(status, json=body)

    return MollieCaptureGateway(MollieClient(KEY, transport=httpx.MockTransport(handler)), _Payments(tx)), seen


def test_only_an_authorized_payment_of_the_order_is_pending():
    assert _gateway(_tx(), {})[0].pending_capture_for_order(5) == PAYMENT_ID
    assert _gateway(_tx(), {})[0].pending_capture_for_order(6) is None
    assert _gateway(_tx(status="COMPLETED"), {})[0].pending_capture_for_order(5) is None


def test_capture_takes_the_money_with_the_idempotency_key():
    tx = _tx()
    gateway, seen = _gateway(tx, {("POST", f"/v2/payments/{PAYMENT_ID}/captures"): (201, {"id": "cpt_1", "status": "pending"})})
    result = gateway.capture(PAYMENT_ID, idempotency_key="zenshop-capture-order-5")
    assert result.success and result.transaction_id == PAYMENT_ID and tx.status == "COMPLETED"
    assert seen == [("POST", f"/v2/payments/{PAYMENT_ID}/captures", "zenshop-capture-order-5")]


def test_capturing_what_was_already_captured_is_a_success():
    tx = _tx()
    gateway, _ = _gateway(tx, {
        ("POST", f"/v2/payments/{PAYMENT_ID}/captures"): (422, {"detail": "already"}),
        ("GET", f"/v2/payments/{PAYMENT_ID}"): (200, {"id": PAYMENT_ID, "status": "paid"}),
    })
    assert gateway.capture(PAYMENT_ID).success and tx.status == "COMPLETED"


def test_a_lapsed_hold_or_an_unreachable_mollie_fails_the_capture_clearly_and_changes_nothing():
    tx = _tx()
    gateway, _ = _gateway(tx, {
        ("POST", f"/v2/payments/{PAYMENT_ID}/captures"): (422, {"detail": "expired"}),
        ("GET", f"/v2/payments/{PAYMENT_ID}"): (200, {"id": PAYMENT_ID, "status": "expired"}),
    })
    result = gateway.capture(PAYMENT_ID)
    assert not result.success and "expired" in result.error_message and tx.status == "AUTHORIZED"
    down, _ = _gateway(_tx(), {("POST", f"/v2/payments/{PAYMENT_ID}/captures"): (500, {}), ("GET", f"/v2/payments/{PAYMENT_ID}"): (500, {})})
    assert "Try again" in down.capture(PAYMENT_ID).error_message


def test_a_failed_capture_resource_blocks_the_shipment():
    gateway, _ = _gateway(_tx(), {("POST", f"/v2/payments/{PAYMENT_ID}/captures"): (201, {"id": "cpt_1", "status": "failed"})})
    assert not gateway.capture(PAYMENT_ID).success


def test_void_releases_the_hold_and_an_already_lapsed_one_counts_as_released():
    tx = _tx()
    gateway, seen = _gateway(tx, {})
    assert gateway.void(PAYMENT_ID, idempotency_key="zenshop-void-order-5").success and tx.status == "VOIDED"
    assert seen == [("POST", f"/v2/payments/{PAYMENT_ID}/release-authorization", "zenshop-void-order-5")]
    tx2 = _tx()
    lapsed, _ = _gateway(tx2, {
        ("POST", f"/v2/payments/{PAYMENT_ID}/release-authorization"): (422, {"detail": "no"}),
        ("GET", f"/v2/payments/{PAYMENT_ID}"): (200, {"id": PAYMENT_ID, "status": "canceled"}),
    })
    assert lapsed.void(PAYMENT_ID).success and tx2.status == "VOIDED"


def test_a_payment_not_waiting_for_a_capture_is_refused_and_simulations_move_no_money():
    assert not _gateway(_tx(status="COMPLETED"), {})[0].capture(PAYMENT_ID).success
    assert not _gateway(None, {})[0].void(PAYMENT_ID).success
    sim = _tx(payment_id="sim_tr_x")
    gateway, seen = _gateway(sim, {})
    assert gateway.capture("sim_tr_x").success and not seen and sim.status == "COMPLETED"
