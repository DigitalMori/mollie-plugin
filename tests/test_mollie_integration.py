"""Mollie against the real application: HTTP routes, quote, order creation and the webhook (simulated gateway)."""

import json

import httpx
import pytest
from sqlalchemy import text

from app.core.config import settings
from app.core.security import create_access_token
from app.db.models import OrderORM, UserORM
from app.main import app
from app.plugins.mollie import router as mollie_router
from app.plugins.mollie.client import MollieClient
from tests.conftest import client, customer_headers, db_session, registered_customer, setup_test_db, test_product  # noqa: F401

BASE = "/api/v1/plugins/mollie"


@pytest.fixture(autouse=True)
def _simulation(setup_test_db, monkeypatch, db_session, registered_customer):
    monkeypatch.setattr(settings, "DEBUG", True)
    registered_customer.email_verified_at = registered_customer.created_at
    db_session.commit()


def _body(product, **extra):
    return {"items": [{"product_id": product.id, "quantity": 1}], "shipping_name": "Luigi Verdi", "shipping_address": "Via Roma 1",
            "shipping_city": "Roma", "shipping_postal_code": "00100", "shipping_email": "luigi@zenshop.com", **extra}


def test_config_reports_an_unconfigured_gateway(client):
    data = client.get(f"{BASE}/config").json()
    assert data["is_configured"] is False and data["currency"]


def test_simulated_payment_places_exactly_one_order(client, customer_headers, test_product, db_session):
    created = client.post(f"{BASE}/create-payment", json=_body(test_product), headers=customer_headers)
    assert created.status_code == 200, created.text
    payment = created.json()
    assert payment["is_simulated"] and payment["url"] is None and len(payment["reference"]) == 32

    confirmed = client.post(f"{BASE}/confirm", json={"reference": payment["reference"]}, headers=customer_headers)
    assert confirmed.status_code == 200, confirmed.text
    result = confirmed.json()
    assert result["success"] and result["is_simulated"] and result["payment_method"] == "Mollie"
    assert db_session.query(OrderORM).filter(OrderORM.payment_reference == result["transaction_id"]).count() == 1

    again = client.post(f"{BASE}/confirm", json={"reference": payment["reference"]}, headers=customer_headers)
    assert again.status_code == 200 and again.json().get("idempotent") is True
    assert db_session.query(OrderORM).filter(OrderORM.payment_reference == result["transaction_id"]).count() == 1


def test_another_account_cannot_claim_the_payment(client, customer_headers, test_product, db_session):
    reference = client.post(f"{BASE}/create-payment", json=_body(test_product), headers=customer_headers).json()["reference"]
    other = UserORM(email="other@zenshop.com", first_name="O", last_name="T", password="hashedpassword123", is_active=True,
                    email_verified_at=db_session.query(UserORM).first().created_at)
    db_session.add(other)
    db_session.commit()
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(other.id), "role": "customer", "user_id": other.id})}
    assert client.post(f"{BASE}/confirm", json={"reference": reference}, headers=headers).status_code == 403


def test_payment_endpoints_require_a_signed_in_customer(client, test_product):
    assert client.post(f"{BASE}/create-payment", json=_body(test_product)).status_code in (401, 403)
    assert client.post(f"{BASE}/confirm", json={"reference": "a" * 32}).status_code in (401, 403)


def test_a_malformed_reference_is_refused_before_any_lookup(client, customer_headers):
    assert client.post(f"{BASE}/confirm", json={"reference": "../../x"}, headers=customer_headers).status_code == 422


def test_webhook_answers_200_for_unknown_ids_and_junk_without_leaking(client):
    for body in ("id=tr_doesnotexist1", "id=", "garbage", "id=../../etc"):
        response = client.post(f"{BASE}/webhook", content=body, headers={"content-type": "application/x-www-form-urlencoded"})
        assert response.status_code == 200 and response.text == ""


def test_webhook_rejects_oversized_bodies(client):
    assert client.post(f"{BASE}/webhook", content="id=" + "a" * 20000).status_code == 413


def test_real_payment_flow_is_settled_by_the_webhook_with_a_mollie_lookup(client, customer_headers, test_product, db_session, monkeypatch):
    """The browser never returns: Mollie's webhook alone creates the order, after fetching the payment."""
    state = {}

    def mollie(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            state["reference"] = body["metadata"]["reference"]
            state["amount"] = body["amount"]
            assert body["webhookUrl"].endswith("/api/v1/plugins/mollie/webhook")
            return httpx.Response(201, json={"id": "tr_realflow1", "status": "open", "_links": {"checkout": {"href": "https://pay.example/c"}}})
        return httpx.Response(200, json={"id": "tr_realflow1", "status": "paid", "method": "ideal", "amount": state["amount"],
                                         "metadata": {"reference": state["reference"]}})

    live = MollieClient("test_" + "k" * 30, transport=httpx.MockTransport(mollie))
    app.dependency_overrides[mollie_router.get_mollie_client] = lambda: live
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["shop.example.com", *settings.ALLOWED_HOSTS], raising=False)
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://shop.example.com", raising=False)
    try:
        created = client.post(f"{BASE}/create-payment", json=_body(test_product), headers=customer_headers)
        assert created.status_code == 200, created.text
        assert created.json()["url"] == "https://pay.example/c" and not created.json()["is_simulated"]
        assert db_session.query(OrderORM).filter(OrderORM.payment_reference == "tr_realflow1").count() == 0

        hook = client.post(f"{BASE}/webhook", content="id=tr_realflow1", headers={"content-type": "application/x-www-form-urlencoded"})
        assert hook.status_code == 200
        orders = db_session.query(OrderORM).filter(OrderORM.payment_reference == "tr_realflow1").all()
        assert len(orders) == 1 and "iDEAL" in orders[0].payment_method

        client.post(f"{BASE}/webhook", content="id=tr_realflow1", headers={"content-type": "application/x-www-form-urlencoded"})
        db_session.expire_all()
        assert db_session.query(OrderORM).filter(OrderORM.payment_reference == "tr_realflow1").count() == 1
    finally:
        app.dependency_overrides.pop(mollie_router.get_mollie_client, None)
