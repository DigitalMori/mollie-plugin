"""Mollie refunds through ZenShop returns, refunds/chargebacks seen by the webhook, delayed (bank transfer) payments."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx

from app.plugins.mollie.client import MollieClient
from app.plugins.mollie.finalizer import MollieOrderFinalizer
from app.plugins.mollie.reconciliation import is_payment_pending
from app.plugins.mollie.refunds import MollieRefundGateway
from app.plugins.mollie.webhooks import MollieWebhookHandler

KEY = "test_" + "a" * 30
PAYMENT_ID = "tr_abc123"


def _tx(**overrides):
    values = dict(id=1, payment_id=PAYMENT_ID, order_id=7, status="COMPLETED", amount=110.0, currency="USD",
                  base_amount=100.0, base_currency="EUR", exchange_rate=1.1, reference="ref")
    values.update(overrides)
    return SimpleNamespace(**values)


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


def _gateway(tx, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(headers=dict(request.headers), body=json.loads(request.content or b"{}"), url=str(request.url))
        return httpx.Response(201, json={"id": "re_1", "amountRemaining": {"currency": "USD", "value": "80.00"}})

    return MollieRefundGateway(MollieClient(KEY, transport=httpx.MockTransport(handler)), _Payments(tx))


# ---- gateway ----------------------------------------------------------------------------------------------

def test_a_partial_refund_is_converted_to_the_charged_currency_and_idempotent():
    seen = {}
    result = _gateway(_tx(), seen).refund(PAYMENT_ID, 20.0, idempotency_key="zenshop-return-5")
    assert result.success and result.transaction_id == "re_1"
    assert seen["url"].endswith(f"/payments/{PAYMENT_ID}/refunds")
    assert seen["body"]["amount"] == {"currency": "USD", "value": "22.00"}
    assert seen["headers"]["idempotency-key"] == "zenshop-return-5"


def test_refunding_the_whole_payment_sends_exactly_what_was_charged():
    seen = {}
    assert _gateway(_tx(exchange_rate=1.0999999), seen).refund(PAYMENT_ID, 100.0).success
    assert seen["body"]["amount"]["value"] == "110.00"


def test_without_an_amount_the_remaining_balance_is_refunded():
    class Remaining(MollieClient):
        def retrieve_payment(self, payment_id):
            return {"amountRemaining": {"currency": "USD", "value": "80.00"}}

    seen = {}
    client = Remaining(KEY, transport=httpx.MockTransport(lambda r: (seen.update(body=json.loads(r.content)) or httpx.Response(201, json={"id": "re_2"}))))
    assert MollieRefundGateway(client, _Payments(_tx())).refund(PAYMENT_ID).success
    assert seen["body"]["amount"]["value"] == "80.00"


def test_mollie_errors_become_a_failed_result_not_an_exception():
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(422, json={"detail": "too much"})))
    result = MollieRefundGateway(client, _Payments(_tx())).refund(PAYMENT_ID, 20.0)
    assert not result.success and "too much" in result.error_message


def test_only_a_completed_payment_with_an_order_is_found_and_simulations_move_no_money():
    assert _gateway(_tx(), {}).transaction_for_order(7) == PAYMENT_ID
    assert _gateway(_tx(), {}).transaction_for_order(8) is None
    assert _gateway(_tx(status="PAID"), {}).transaction_for_order(7) is None
    assert not _gateway(None, {}).refund(PAYMENT_ID, 1.0).success
    seen = {}
    sim = _tx(payment_id="sim_tr_x")
    assert _gateway(sim, seen).refund("sim_tr_x", 1.0).success and not seen


# ---- refunds and chargebacks seen by the webhook -------------------------------------------------------------

def _handler(tx, payment, order):
    orders = MagicMock()
    finalizer = MollieOrderFinalizer(
        payments=_Payments(tx), orders=orders, order_lookup=lambda _id: order,
        order_by_payment_reference=lambda _ref: None, environment="test",
    )
    client = MagicMock()
    client.retrieve_payment.return_value = payment
    return MollieWebhookHandler(client, _Payments(tx), finalizer, lambda _id: None), orders


def _payment(**extra):
    return {"id": PAYMENT_ID, "status": "paid", "amount": {"currency": "USD", "value": "110.00"}, **extra}


def test_a_full_refund_made_in_mollie_cancels_the_unshipped_order():
    tx, order = _tx(), SimpleNamespace(id=7, order_number="A1", status="processing")
    handler, orders = _handler(tx, _payment(amountRefunded={"currency": "USD", "value": "110.00"}), order)
    handler.handle(PAYMENT_ID)
    assert tx.status == "REFUNDED"
    orders.update_status.assert_called_once_with(order_id=7, new_status="cancelled")


def test_a_partial_refund_leaves_the_order_alone():
    tx, order = _tx(), SimpleNamespace(id=7, order_number="A1", status="shipped")
    handler, orders = _handler(tx, _payment(amountRefunded={"currency": "USD", "value": "22.00"}), order)
    handler.handle(PAYMENT_ID)
    assert tx.status == "COMPLETED"
    orders.update_status.assert_not_called()


def test_a_refund_of_a_shipped_order_never_cancels_it():
    tx, order = _tx(), SimpleNamespace(id=7, order_number="A1", status="refunded")
    handler, orders = _handler(tx, _payment(amountRefunded={"currency": "USD", "value": "110.00"}), order)
    handler.handle(PAYMENT_ID)
    orders.update_status.assert_not_called()


def test_a_chargeback_puts_the_unshipped_order_back_to_pending_once():
    tx, order = _tx(), SimpleNamespace(id=7, order_number="A1", status="processing")
    handler, orders = _handler(tx, _payment(amountChargedBack={"currency": "USD", "value": "110.00"}), order)
    handler.handle(PAYMENT_ID)
    orders.update_status.assert_called_once_with(order_id=7, new_status="pending")


def test_a_paid_payment_already_refunded_never_becomes_an_order():
    tx = _tx(order_id=None, status="CREATED")
    handler, orders = _handler(tx, _payment(amountRefunded={"currency": "USD", "value": "110.00"}), None)
    handler.handle(PAYMENT_ID)
    assert tx.status == "REFUNDED"
    orders.create_order.assert_not_called()


def test_a_notification_for_another_payment_changes_nothing():
    tx, order = _tx(), SimpleNamespace(id=7, order_number="A1", status="processing")
    other = {**_payment(amountRefunded={"currency": "USD", "value": "110.00"}), "id": "tr_other"}
    handler, orders = _handler(tx, other, order)
    handler.handle(PAYMENT_ID)
    assert tx.status == "COMPLETED"
    orders.update_status.assert_not_called()


# ---- delayed payments -----------------------------------------------------------------------------------------

def test_bank_transfer_and_sepa_are_pending_but_an_abandoned_payment_is_not():
    assert is_payment_pending({"status": "open", "method": "banktransfer"})
    assert is_payment_pending({"status": "pending", "method": "directdebit"})
    assert not is_payment_pending({"status": "open", "method": "ideal"})
    assert not is_payment_pending({"status": "open"})
    assert not is_payment_pending({"status": "paid", "method": "banktransfer"})
    assert not is_payment_pending({"status": "expired", "method": "banktransfer"})
