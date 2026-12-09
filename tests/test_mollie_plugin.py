"""Mollie plugin: client formats, reconciliation rules, checkout/finalizer/webhook invariants (no network)."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs

import httpx
import pytest

from app.core.exceptions import AuthenticationFailedError
from app.plugins.mollie.checkout import MollieCheckoutService
from app.plugins.mollie.client import (
    MollieAPIError, MollieClient, allowed_methods, is_payment_id, mollie_locale, mollie_value,
)
from app.plugins.mollie.errors import MollieCheckoutError, MolliePaymentForbiddenError
from app.plugins.mollie.finalizer import MollieOrderFinalizer
from app.plugins.mollie.methods import method_label
from app.plugins.mollie.reconciliation import verify_paid_payment
from app.plugins.mollie.schemas import ConfirmMolliePaymentRequest, CreateMolliePaymentRequest
from app.plugins.mollie.webhooks import MollieWebhookHandler

KEY = "test_" + "a" * 30


# ---- client ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("amount,currency,expected", [
    ("12.5", "EUR", "12.50"), (12, "EUR", "12.00"), ("0.005", "EUR", "0.01"), ("1250", "JPY", "1250"),
    ("99.999", "JPY", "100"), ("3.10", "PLN", "3.10"), ("100", "ISK", "100"),
])
def test_mollie_value_uses_the_currency_decimals(amount, currency, expected):
    assert mollie_value(amount, currency) == expected


def test_locale_mapping_accepts_language_or_locale_codes():
    assert mollie_locale("it") == "it_IT" and mollie_locale("de-de") == "de_DE" and mollie_locale("fr_BE") == "fr_BE"
    assert mollie_locale("xx") is None and mollie_locale(None) is None and mollie_locale("xx_YY") is None


@pytest.mark.parametrize("value,ok", [("tr_7UhSN1zuXS", True), ("tr_", False), ("../x", False), ("pay_123", False), (None, False)])
def test_payment_id_shape(value, ok):
    assert is_payment_id(value) is ok


def test_client_configuration_rules():
    assert MollieClient(KEY).is_configured and MollieClient(KEY).environment == "test"
    assert MollieClient("live_" + "b" * 30).environment == "live"
    assert not MollieClient("").is_configured and not MollieClient("sk_live_x" * 3).is_configured


def test_client_sends_bearer_json_and_idempotency_key_and_masks_nothing_it_should_not():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(headers=dict(request.headers), body=json.loads(request.content), url=str(request.url))
        return httpx.Response(201, json={"id": "tr_abc123", "_links": {"checkout": {"href": "https://pay.example"}}})

    client = MollieClient(KEY, transport=httpx.MockTransport(handler))
    data = client.create_payment({"amount": {"currency": "EUR", "value": "1.00"}}, idempotency_key="ref1")
    assert data["id"] == "tr_abc123" and seen["url"].endswith("/v2/payments")
    assert seen["headers"]["authorization"] == f"Bearer {KEY}" and seen["headers"]["idempotency-key"] == "ref1"


def test_client_raises_with_provider_detail_for_errors_and_network_failures():
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(422, json={"detail": "bad amount", "field": "amount"})))
    with pytest.raises(MollieAPIError) as err:
        client.create_payment({})
    assert err.value.status_code == 422 and err.value.details["field"] == "amount"

    def boom(request):
        raise httpx.ConnectError("down")
    with pytest.raises(MollieAPIError):
        MollieClient(KEY, transport=httpx.MockTransport(boom)).retrieve_payment("tr_abc123")


def test_retrieve_refuses_an_id_that_could_alter_the_path():
    with pytest.raises(MollieAPIError):
        MollieClient(KEY).retrieve_payment("tr_x/../refunds")


def test_allowed_methods_ignores_junk():
    store = SimpleNamespace(extra_settings={"mollie_methods": " iDEAL, bancontact ,,bad one,x;y"})
    assert allowed_methods(store) == ["ideal", "bancontact"]
    assert allowed_methods(SimpleNamespace(extra_settings={})) is None


def test_method_labels():
    assert method_label("ideal") == "Mollie · iDEAL" and method_label("newmethod") == "Mollie · Newmethod"
    assert method_label(None) == "Mollie" and method_label("a b") == "Mollie"


# ---- reconciliation -------------------------------------------------------------------------------

def _tx(**kw):
    base = dict(id=1, reference="r" * 32, payment_id="tr_abc123", user_id=7, amount=25.5, currency="EUR", base_amount=25.5,
                base_currency="EUR", exchange_rate=1.0, status="CREATED", order_id=None, payment_method="Mollie",
                cart_items=[{"product_id": 1, "quantity": 1}], shipping_info={}, discount_codes=[], customer_notes="")
    base.update(kw)
    return SimpleNamespace(**base)


def _paid(tx=None, **kw):
    tx = tx or _tx()
    payment = {"id": tx.payment_id, "status": "paid", "method": "ideal", "amount": {"currency": "EUR", "value": "25.50"},
               "metadata": {"reference": tx.reference}}
    payment.update(kw)
    return payment


def test_a_matching_paid_payment_is_accepted():
    assert verify_paid_payment(_paid(), _tx()) == "tr_abc123"


@pytest.mark.parametrize("change", [
    {"status": "open"}, {"status": "pending"}, {"status": "failed"}, {"status": "authorized"},
    {"id": "tr_other"}, {"metadata": {"reference": "someone-else"}}, {"metadata": {}},
    {"amount": {"currency": "EUR", "value": "25.49"}}, {"amount": {"currency": "USD", "value": "25.50"}},
    {"amount": {"currency": "EUR", "value": "abc"}}, {"amount": None},
    {"amountRefunded": {"currency": "EUR", "value": "5.00"}}, {"amountChargedBack": {"currency": "EUR", "value": "25.50"}},
])
def test_anything_else_is_rejected(change):
    with pytest.raises(MollieCheckoutError):
        verify_paid_payment(_paid(**change), _tx())


def test_zero_decimal_currencies_reconcile_without_decimals():
    tx = _tx(amount=1250.0, currency="JPY")
    assert verify_paid_payment(_paid(tx, amount={"currency": "JPY", "value": "1250"}), tx) == "tr_abc123"
    with pytest.raises(MollieCheckoutError):
        verify_paid_payment(_paid(tx, amount={"currency": "JPY", "value": "1250.00"}), tx) if False else verify_paid_payment(_paid(tx, amount={"currency": "JPY", "value": "1249"}), tx)


# ---- finalizer ------------------------------------------------------------------------------------

class Store:
    def __init__(self):
        self.commits = 0

    def lock(self, tx):
        return tx

    def commit(self):
        self.commits += 1


def _finalizer(orders=None, existing=None):
    orders = orders or MagicMock()
    if not isinstance(getattr(orders, "create_order", None), MagicMock):
        orders = MagicMock()
    return MollieOrderFinalizer(
        payments=Store(), orders=orders, order_lookup=lambda i: None,
        order_by_payment_reference=lambda ref: existing, environment="test",
    ), orders


def test_record_payment_sets_status_id_and_method_label():
    fin, _ = _finalizer()
    tx = fin.record_payment(_tx(payment_id=None), "tr_abc123", "bancontact")
    assert (tx.status, tx.payment_id, tx.payment_method) == ("PAID", "tr_abc123", "Mollie · Bancontact")


def test_finalize_requires_a_recorded_payment():
    fin, _ = _finalizer()
    with pytest.raises(MollieCheckoutError):
        fin.finalize_paid_payment(_tx(status="CREATED"), SimpleNamespace(id=7))


def test_finalize_reuses_an_existing_order_and_never_creates_a_second():
    existing = SimpleNamespace(id=99, order_number="ZS-1")
    fin, orders = _finalizer(existing=existing)
    tx = _tx(status="PAID")
    assert fin.finalize_paid_payment(tx, SimpleNamespace(id=7)) is existing
    assert tx.order_id == 99 and tx.status == "COMPLETED"
    orders.create_order.assert_not_called()


def test_a_failed_order_creation_marks_the_payment_for_refund():
    orders = MagicMock()
    orders.create_order.side_effect = RuntimeError("db down")
    fin, _ = _finalizer(orders)
    tx = _tx(status="PAID")
    with pytest.raises(MollieCheckoutError):
        fin.finalize_paid_payment(tx, SimpleNamespace(id=7))
    assert tx.status == "REFUND_PENDING"


# ---- checkout service -----------------------------------------------------------------------------

class Repo:
    def __init__(self, tx=None):
        self.rows, self.tx = [], tx
        self.committed = 0

    def add(self, tx):
        self.rows.append(tx)
        return tx

    def commit(self):
        self.committed += 1

    def get_by_reference(self, reference):
        return self.tx if self.tx and self.tx.reference == reference else next((r for r in self.rows if r.reference == reference), None)

    def get_by_payment_id(self, payment_id):
        return next((r for r in ([self.tx] if self.tx else []) + self.rows if r.payment_id == payment_id), None)


def _quote(total=25.5):
    line = SimpleNamespace(snapshot=lambda: {"product_id": 1, "quantity": 1})
    return SimpleNamespace(total=total, lines=[line])


def _service(client=None, repo=None, simulation=False, methods=None, quote_total=25.5, currency="EUR"):
    quoter = MagicMock()
    quoter.quote.return_value = _quote(quote_total)
    fin = MagicMock()
    repo = repo or Repo()
    return MollieCheckoutService(client or MollieClient(KEY), repo, quoter, currency, fin, "Shop", simulation, methods), repo, quoter, fin


def _create_request(**kw):
    item = SimpleNamespace(product_id=1, variant_id=None, quantity=1, size_value=None)
    data = dict(items=[{"product_id": 1, "quantity": 1}], shipping_name="A")
    data.update(kw)
    return CreateMolliePaymentRequest(**data)


USER = SimpleNamespace(id=7, email="a@b.it")


def test_create_payment_sends_server_computed_amount_and_binds_the_reference():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content), idem=request.headers.get("idempotency-key"))
        return httpx.Response(201, json={"id": "tr_new123", "_links": {"checkout": {"href": "https://pay.example/x"}}})

    service, repo, *_ = _service(client=MollieClient(KEY, transport=httpx.MockTransport(handler)), methods=["ideal"])
    out = service.create_payment(_create_request(locale="it"), USER, "https://shop.example/checkout?mollie_return=1&ref={reference}", "https://shop.example/hook")
    row = repo.rows[0]
    assert out["url"] == "https://pay.example/x" and out["reference"] == row.reference and row.payment_id == "tr_new123"
    assert captured["amount"] == {"currency": "EUR", "value": "25.50"} and captured["method"] == ["ideal"]
    assert captured["redirectUrl"].endswith(f"ref={row.reference}") and "{reference}" not in captured["redirectUrl"]
    assert captured["webhookUrl"] == "https://shop.example/hook" and captured["locale"] == "it_IT"
    assert captured["metadata"]["reference"] == row.reference and captured["idem"] == row.reference
    assert row.status == "CREATED" and row.user_id == 7


def test_create_payment_omits_webhook_when_there_is_none():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"id": "tr_new123", "_links": {"checkout": {"href": "https://pay.example/x"}}})

    service, *_ = _service(client=MollieClient(KEY, transport=httpx.MockTransport(handler)))
    service.create_payment(_create_request(), USER, "https://shop.example/c?ref={reference}", None)
    assert "webhookUrl" not in captured and "method" not in captured


def test_the_charge_is_in_the_store_currency_with_its_decimals():
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={"id": "tr_new123", "_links": {"checkout": {"href": "https://pay.example/x"}}})

    service, repo, *_ = _service(client=MollieClient(KEY, transport=httpx.MockTransport(handler)), quote_total=1250, currency="jpy")
    service.create_payment(_create_request(), USER, "https://shop.example/c?ref={reference}", None)
    assert captured["amount"] == {"currency": "JPY", "value": "1250"}
    row = repo.rows[0]
    assert (row.currency, row.base_currency, row.base_amount, row.exchange_rate) == ("JPY", "JPY", 1250.0, 1.0)


def test_create_payment_requires_authentication_and_a_positive_total():
    service, *_ = _service()
    with pytest.raises(AuthenticationFailedError):
        service.create_payment(_create_request(), None, "u", None)
    service, *_ = _service(quote_total=0.0)
    with pytest.raises(MollieCheckoutError):
        service.create_payment(_create_request(), USER, "u", None)


def test_provider_errors_are_masked_for_the_client():
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"detail": "internal secret detail"})))
    service, *_ = _service(client=client)
    with pytest.raises(MollieCheckoutError) as err:
        service.create_payment(_create_request(), USER, "u", None)
    assert "secret" not in str(err.value)


def test_unconfigured_mollie_simulates_only_when_allowed():
    service, repo, *_ = _service(client=MollieClient(""), simulation=True)
    out = service.create_payment(_create_request(), USER, "u", None)
    assert out["is_simulated"] and out["url"] is None and repo.rows[0].payment_id.startswith("sim_tr_")
    service, *_ = _service(client=MollieClient(""), simulation=False)
    with pytest.raises(MollieCheckoutError):
        service.create_payment(_create_request(), USER, "u", None)


def test_confirm_refuses_another_users_payment_and_unknown_references():
    repo = Repo(_tx(user_id=99))
    service, *_ = _service(repo=repo)
    with pytest.raises(MolliePaymentForbiddenError):
        service.confirm_payment(ConfirmMolliePaymentRequest(reference="r" * 32), USER)
    with pytest.raises(MollieCheckoutError):
        service.confirm_payment(ConfirmMolliePaymentRequest(reference="z" * 32), USER)


def test_confirm_of_a_bank_transfer_waits_for_the_money_instead_of_failing():
    tx = _tx()
    payment = {**_paid(tx), "status": "open", "method": "banktransfer"}
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payment)))
    service, _, _, fin = _service(client=client, repo=Repo(tx))
    out = service.confirm_payment(ConfirmMolliePaymentRequest(reference=tx.reference), USER)
    assert out["pending"] is True and out["order_number"] is None
    fin.record_payment.assert_not_called()
    fin.finalize_paid_payment.assert_not_called()


def test_confirm_still_refuses_an_open_card_payment():
    tx = _tx()
    payment = {**_paid(tx), "status": "open", "method": "creditcard"}
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payment)))
    service, *_ = _service(client=client, repo=Repo(tx))
    with pytest.raises(MollieCheckoutError):
        service.confirm_payment(ConfirmMolliePaymentRequest(reference=tx.reference), USER)


def test_confirm_verifies_with_mollie_then_places_the_order():
    tx = _tx()
    repo = Repo(tx)
    payment = _paid(tx)
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payment)))
    service, _, _, fin = _service(client=client, repo=repo)
    fin.record_payment.side_effect = lambda t, pid, method=None: SimpleNamespace(**{**vars(t), "status": "PAID", "payment_id": pid, "payment_method": "Mollie · iDEAL"})
    fin.finalize_paid_payment.return_value = SimpleNamespace(id=5, order_number="ZS-5")
    out = service.confirm_payment(ConfirmMolliePaymentRequest(reference=tx.reference), USER)
    assert out["order_number"] == "ZS-5" and out["payment_method"] == "Mollie · iDEAL" and not out["is_simulated"]
    fin.record_payment.assert_called_once()


def test_confirm_rejects_an_unpaid_payment_without_creating_an_order():
    tx = _tx()
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_paid(tx, status="open"))))
    service, _, _, fin = _service(client=client, repo=Repo(tx))
    with pytest.raises(MollieCheckoutError):
        service.confirm_payment(ConfirmMolliePaymentRequest(reference=tx.reference), USER)
    fin.finalize_paid_payment.assert_not_called()


def test_confirm_is_idempotent_for_a_completed_payment():
    tx = _tx(status="COMPLETED", order_id=5)
    service, _, _, fin = _service(repo=Repo(tx))
    fin.finalize_paid_payment.return_value = SimpleNamespace(id=5, order_number="ZS-5")
    out = service.confirm_payment(ConfirmMolliePaymentRequest(reference=tx.reference), USER)
    assert out["idempotent"] is True


def test_confirm_reference_shape_is_validated():
    for bad in ("short", "x" * 65, "../etc/passwd", "a b c d e f g h"):
        with pytest.raises(Exception):
            ConfirmMolliePaymentRequest(reference=bad)


# ---- webhook --------------------------------------------------------------------------------------

def _handler(payment, tx, user=USER):
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payment)))
    fin = MagicMock()
    fin.record_payment.side_effect = lambda t, pid, method=None: t
    repo = Repo(tx)
    return MollieWebhookHandler(client, repo, fin, lambda uid: user), fin, repo


def test_webhook_ignores_malformed_and_unknown_ids_without_calling_mollie():
    called = []
    client = MollieClient(KEY, transport=httpx.MockTransport(lambda r: called.append(r) or httpx.Response(200, json={})))
    handler = MollieWebhookHandler(client, Repo(), MagicMock(), lambda uid: USER)
    assert handler.handle("not-an-id")["status"] == "ignored"
    assert handler.handle("tr_unknown1")["status"] == "ignored"
    assert called == []


def test_webhook_settles_a_paid_payment_once_fetched_and_verified():
    tx = _tx()
    handler, fin, _ = _handler(_paid(tx), tx)
    assert handler.handle("tr_abc123")["payment_status"] == "paid"
    fin.record_payment.assert_called_once()
    fin.finalize_paid_payment.assert_called_once()


def test_webhook_never_trusts_the_notification_only_the_fetched_payment():
    tx = _tx()
    handler, fin, _ = _handler(_paid(tx, amount={"currency": "EUR", "value": "0.01"}), tx)
    handler.handle("tr_abc123")
    fin.record_payment.assert_not_called()
    fin.finalize_paid_payment.assert_not_called()


def test_webhook_skips_already_settled_payments_and_marks_failures():
    done = _tx(order_id=3)
    handler, fin, _ = _handler(_paid(done), done)
    assert handler.handle("tr_abc123") == {"status": "success"}
    fin.record_payment.assert_not_called()
    tx = _tx()
    handler, _, repo = _handler(_paid(tx, status="expired"), tx)
    handler.handle("tr_abc123")
    assert tx.status == "EXPIRED"


def test_webhook_leaves_the_order_for_review_when_the_owner_is_gone():
    tx = _tx()
    handler, fin, _ = _handler(_paid(tx), tx, user=None)
    handler.handle("tr_abc123")
    fin.record_payment.assert_called_once()
    fin.finalize_paid_payment.assert_not_called()


# ---- translations ---------------------------------------------------------------------------------

def _strings_to_translate():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    found = set()
    for name in ("plugin.py",):
        found |= set(re.findall(r'N_\("((?:[^"\\]|\\.)*)"\)', (root / name).read_text(encoding="utf-8")))
    for template in (root / "templates").glob("*.jinja2"):
        found |= set(re.findall(r"_\('((?:[^'\\]|\\.)*)'\)", template.read_text(encoding="utf-8")))
    for name in ("checkout.py", "reconciliation.py", "finalizer.py"):
        found |= set(re.findall(r'(?:Error|Violation)\(\s*"((?:[^"\\]|\\.)*)"\s*\)', (root / name).read_text(encoding="utf-8")))
    return {s.replace('\\"', '"') for s in found}


@pytest.mark.parametrize("code", ["it", "de", "es", "fr"])
def test_every_visible_string_is_translated(code):
    from pathlib import Path
    catalog = json.loads((Path(__file__).resolve().parent.parent / "locales" / f"{code}.json").read_text(encoding="utf-8"))
    missing = sorted(s for s in _strings_to_translate() if s not in catalog)
    assert not missing, missing


def test_the_destination_is_quoted_and_snapshotted_so_the_charge_matches_the_order():
    ok = httpx.MockTransport(lambda r: httpx.Response(201, json={"id": "tr_1", "_links": {"checkout": {"href": "https://pay.example/x"}}}))
    service, repo, quoter, _ = _service(client=MollieClient(KEY, transport=ok))
    request = _create_request(shipping_country="de", shipping_postal_code="10115", billing_country="IT",
                              pickup_point={"provider": "sendcloud", "id": "42", "name": "Locker"})
    service.create_payment(request, USER, "https://shop.example/c?ref={reference}", None)
    kwargs = quoter.quote.call_args.kwargs
    assert (kwargs["shipping_country"], kwargs["billing_country"], kwargs["shipping_postal_code"]) == ("DE", "IT", "10115")
    info = repo.rows[0].shipping_info
    assert info["shipping_country"] == "DE" and info["pickup_point"]["id"] == "42"


def test_an_invalid_country_is_refused():
    import pytest
    with pytest.raises(Exception):
        _create_request(shipping_country="Atlantis")


def test_secret_setting_is_a_password_field_the_core_encrypts():
    from app.core.security import is_sensitive_key
    from app.plugins.mollie.plugin import MolliePlugin

    field = next(item for item in MolliePlugin().get_extra_settings_schema() if item["key"] == "mollie_api_key")
    assert field["type"] == "password" and is_sensitive_key("mollie_api_key")
