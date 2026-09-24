"""FastAPI example, Lambda example, replay and reconcile. Real Postgres, fake Stripe API."""
import base64
import importlib
import json

import pytest
import stripe

from conftest import (PLANS, WEBHOOK_SECRET, FakeApi, checkout_session, event, invoice,
                      subscription)
from kita_stripe import Webhook, is_paying
from kita_stripe import claims, ops


@pytest.fixture
def app_env(monkeypatch, db_url, schema):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("KITA_DB_SCHEMA", schema)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("KITA_STRIPE_PLANS", json.dumps(PLANS))
    monkeypatch.setenv("KITA_STRIPE_SUCCESS_URL", "https://example.test/ok")
    monkeypatch.setenv("KITA_STRIPE_CANCEL_URL", "https://example.test/pricing")
    monkeypatch.setenv("KITA_STRIPE_PORTAL_RETURN_URL", "https://example.test/account")
    monkeypatch.delenv("KITA_STRIPE_SSM_PREFIX", raising=False)


def _signed_body(evt):
    body = json.dumps(evt)
    return body, stripe.WebhookSignature.generate_signature_header(body, WEBHOOK_SECRET)


# --- FastAPI ---------------------------------------------------------------

def test_fastapi_webhook_checkout_portal_status(app_env):
    from fastapi.testclient import TestClient

    mod = importlib.reload(importlib.import_module("examples.fastapi_app"))
    fake = FakeApi()
    fake.subscriptions["sub_1"] = subscription()
    mod.webhook._api = fake
    client = TestClient(mod.app)
    user = {"x-demo-user-id": "user_42", "x-demo-user-email": "buyer@example.test"}

    assert client.get("/billing/status", headers=user).json()["paying"] is False

    body, sig = _signed_body(event("checkout.session.completed", checkout_session()))
    r = client.post("/stripe/webhook", content=body, headers={"stripe-signature": sig})
    assert r.status_code == 200 and r.json()["handled"] is True
    r = client.post("/stripe/webhook", content=body, headers={"stripe-signature": sig})
    assert r.status_code == 200 and r.json()["reason"] == "duplicate"
    r = client.post("/stripe/webhook", content=body, headers={"stripe-signature": "t=1,v1=bad"})
    assert r.status_code == 400

    assert client.get("/billing/status", headers=user).json()["paying"] is True

    r = client.post("/billing/checkout", json={"plan": "pro_yearly"}, headers=user)
    assert r.status_code == 200 and r.json()["url"].startswith("https://checkout.stripe.test/")
    _, params, _ = fake.calls[-1]
    assert params["line_items"][0]["price"] == "price_pro_yearly"
    assert params["customer"] == "cus_1" and "customer_email" not in params  # reused, not duplicated
    assert params["subscription_data"]["metadata"]["client_reference_id"] == "user_42"

    r = client.post("/billing/portal", headers=user)
    assert r.status_code == 200 and fake.calls[-1][1]["customer"] == "cus_1"
    assert client.post("/billing/portal", headers={"x-demo-user-id": "nobody"}).status_code == 404


# --- Lambda ----------------------------------------------------------------

@pytest.fixture
def lam(app_env):
    mod = importlib.reload(importlib.import_module("examples.lambda_function"))
    fake = FakeApi()
    fake.subscriptions["sub_1"] = subscription()
    mod._webhook()._api = fake
    yield mod, fake
    if mod._state.get("conn") is not None:
        mod._state["conn"].close()


def test_lambda_rest_api_base64_body_and_mixed_case_header(lam):
    mod, fake = lam
    body, sig = _signed_body(event("checkout.session.completed", checkout_session()))
    apigw = {"httpMethod": "POST", "path": "/v1/stripe/webhook", "isBase64Encoded": True,
             "headers": {"Stripe-Signature": sig}, "body": base64.b64encode(body.encode()).decode()}
    r = mod.lambda_handler(apigw)
    assert r["statusCode"] == 200 and json.loads(r["body"])["handled"] is True
    assert json.loads(mod.lambda_handler(apigw)["body"])["reason"] == "duplicate"
    assert is_paying(mod._conn(), mod._webhook().config, client_reference_id="user_42")
    mod._conn().rollback()


def test_lambda_http_api_v2_and_failure_raises(lam):
    mod, fake = lam
    fake.fail_next = 1
    body, sig = _signed_body(event("checkout.session.completed", checkout_session()))
    v2 = {"rawPath": "/stripe/webhook", "requestContext": {"http": {"method": "POST"}},
          "headers": {"stripe-signature": sig}, "body": body, "isBase64Encoded": False}
    with pytest.raises(RuntimeError):  # counts in Lambda's Errors metric; Stripe retries
        mod.lambda_handler(v2)
    assert mod.lambda_handler(v2)["statusCode"] == 200  # the retry


def test_lambda_checkout_uses_authorizer_user(lam):
    mod, fake = lam
    evt = {"httpMethod": "POST", "path": "/billing/checkout", "body": json.dumps({"plan": "pro_monthly"}),
           "requestContext": {"authorizer": {"userId": "user_9"}}}
    r = mod.lambda_handler(evt)
    assert r["statusCode"] == 200 and fake.calls[-1][1]["client_reference_id"] == "user_9"
    evt["requestContext"] = {}
    assert mod.lambda_handler(evt)["statusCode"] == 401


# --- replay + reconcile ----------------------------------------------------

def test_replay_stuck_event_then_force(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    api.fail_next = 1
    evt = event("invoice.payment_succeeded", invoice())
    api.events.append(evt)
    wh = Webhook(config, api=api)
    assert wh.process(conn, evt).outcome == "failed"  # Stripe gave up after this

    assert ops.replay(conn, wh, evt["id"]).outcome == "processed"
    assert ops.replay(conn, wh, evt["id"]).outcome == "duplicate"
    assert ops.replay(conn, wh, evt["id"], force=True).outcome == "processed"


def test_reconcile_catches_what_webhooks_missed(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    delivered = event("checkout.session.completed", checkout_session())
    missed = event("customer.subscription.updated", subscription(cancel_at_period_end=True))
    api.events += [delivered, missed]
    wh = Webhook(config, api=api)
    wh.process(conn, delivered)

    audit = ops.reconcile(conn, wh, since_seconds=3600, dry_run=True)
    assert audit["missing"] == [missed["id"]] and audit["done"] == [delivered["id"]]

    out = ops.reconcile(conn, wh, since_seconds=3600)
    assert out["processed"] == [missed["id"]] and not out["failed"]
    assert claims.status(conn, config, missed["id"])["status"] == "completed"
    conn.rollback()
    assert ops.reconcile(conn, wh, since_seconds=3600, dry_run=True)["missing"] == []


def test_cli_replay_from_file(app_env, conn, config, tmp_path, monkeypatch):
    from kita_stripe.__main__ import main

    evt = event("customer.subscription.updated", subscription(metadata={"client_reference_id": "user_5"}))
    f = tmp_path / "evt.json"
    f.write_text(json.dumps(evt))
    assert main(["replay", "--file", str(f)]) == 0
    assert main(["replay", "--file", str(f)]) == 0  # duplicate is still success
    assert is_paying(conn, config, client_reference_id="user_5")
    conn.rollback()
    assert main(["status", evt["id"]]) == 0
