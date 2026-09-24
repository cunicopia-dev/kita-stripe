"""Shared fixtures. No real keys, no network calls to Stripe.

DB tests need KITA_STRIPE_TEST_DATABASE_URL (scripts/test-env.sh starts a
throwaway Postgres). stripe-mock tests need STRIPE_MOCK_URL. Each is skipped
when its variable is unset; the pure tests always run.
"""
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kita_stripe import StripeConfig  # noqa: E402

WEBHOOK_SECRET = "whsec_test_" + "x" * 24
PLANS = {"price_pro_monthly": "pro_monthly", "price_pro_yearly": "pro_yearly"}


def make_config(schema="app", **kw):
    base = dict(
        secret_key="sk_test_123",
        webhook_secret=WEBHOOK_SECRET,
        database_url=os.environ.get("KITA_STRIPE_TEST_DATABASE_URL", ""),
        db_schema=schema,
        plans=dict(PLANS),
        success_url="https://example.test/ok?session_id={CHECKOUT_SESSION_ID}",
        cancel_url="https://example.test/pricing",
        portal_return_url="https://example.test/account",
    )
    base.update(kw)
    return StripeConfig(**base)


def apply_schema(conn, schema):
    sql = (ROOT / "schema.sql").read_text().replace("__KITA_SCHEMA__", schema)
    with conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        cur.execute(sql)
    conn.commit()


@pytest.fixture
def db_url():
    url = os.environ.get("KITA_STRIPE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("KITA_STRIPE_TEST_DATABASE_URL not set (run scripts/test-env.sh up)")
    return url


@pytest.fixture
def schema(db_url):
    """A fresh schema per test, schema.sql applied, dropped afterwards."""
    import psycopg

    name = "t_" + uuid.uuid4().hex[:10]
    with psycopg.connect(db_url) as conn:
        apply_schema(conn, name)
    yield name
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {name} CASCADE")


@pytest.fixture
def config(schema):
    return make_config(schema)


@pytest.fixture
def conn(db_url, schema):
    import psycopg

    c = psycopg.connect(db_url)
    yield c
    c.close()


class FakeApi:
    """Stands in for StripeApi. Returns plain dicts, counts calls, can fail on demand."""

    def __init__(self):
        self.subscriptions = {}
        self.charges = {}
        self.events = []
        self.calls = []
        self.fail_next = 0

    def _maybe_fail(self):
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("simulated Stripe API outage")

    def retrieve_subscription(self, sub_id):
        self.calls.append(("retrieve_subscription", sub_id))
        self._maybe_fail()
        return self.subscriptions[sub_id]

    def retrieve_charge(self, charge_id):
        self.calls.append(("retrieve_charge", charge_id))
        self._maybe_fail()
        return self.charges[charge_id]

    def retrieve_event(self, event_id):
        self.calls.append(("retrieve_event", event_id))
        return next(e for e in self.events if e["id"] == event_id)

    def list_events(self, types, created_gte):
        self.calls.append(("list_events", tuple(types), created_gte))
        return iter([e for e in self.events if e["type"] in types and e["created"] >= created_gte])

    def create_checkout_session(self, params, idempotency_key=None):
        self.calls.append(("create_checkout_session", params, idempotency_key))
        return {"id": "cs_test_1", "url": "https://checkout.stripe.test/c/cs_test_1"}

    def create_portal_session(self, params):
        self.calls.append(("create_portal_session", params))
        return {"id": "bps_test_1", "url": "https://billing.stripe.test/p/bps_test_1"}


@pytest.fixture
def api():
    return FakeApi()


# ---------------------------------------------------------------------------
# Event factories: realistic plain-dict Stripe payloads
# ---------------------------------------------------------------------------

def subscription(sub_id="sub_1", customer="cus_1", status="active", price="price_pro_monthly",
                 cancel_at_period_end=False, period_end=None, metadata=None, new_shape=True):
    period_end = period_end or int(time.time()) + 30 * 86400
    item = {"id": "si_1", "object": "subscription_item",
            "price": {"id": price, "object": "price", "product": "prod_1",
                      "lookup_key": None, "currency": "usd", "unit_amount": 900}}
    sub = {"id": sub_id, "object": "subscription", "customer": customer, "status": status,
           "cancel_at_period_end": cancel_at_period_end, "canceled_at": None, "ended_at": None,
           "currency": "usd", "latest_invoice": "in_1", "metadata": metadata or {},
           "items": {"object": "list", "data": [item]}}
    if new_shape:  # API 2025-03+: period end lives on the item
        item["current_period_end"] = period_end
    else:
        sub["current_period_end"] = period_end
    return sub


def event(etype, obj, event_id=None, created=None):
    return {"id": event_id or "evt_" + uuid.uuid4().hex[:16], "object": "event", "type": etype,
            "created": created or int(time.time()), "livemode": False, "api_version": "2026-08-26.dahlia",
            "data": {"object": obj}}


def checkout_session(sub_id="sub_1", customer="cus_1", client_reference_id="user_42",
                     email="buyer@example.test", mode="subscription"):
    return {"id": "cs_1", "object": "checkout.session", "mode": mode, "status": "complete",
            "payment_status": "paid", "customer": customer,
            "subscription": sub_id if mode == "subscription" else None,
            "client_reference_id": client_reference_id,
            "customer_details": {"email": email}, "metadata": {}, "amount_total": 900, "currency": "usd"}


def invoice(sub_id="sub_1", invoice_id="in_2", amount_paid=900, new_shape=True):
    inv = {"id": invoice_id, "object": "invoice", "customer": "cus_1", "amount_paid": amount_paid,
           "currency": "usd", "billing_reason": "subscription_cycle", "customer_email": "buyer@example.test",
           "status": "paid", "created": int(time.time()),
           "status_transitions": {"paid_at": int(time.time())}}
    if new_shape:
        inv["parent"] = {"type": "subscription_details", "subscription_details": {"subscription": sub_id}}
    else:
        inv["subscription"] = sub_id
    return inv


def dispute(dispute_id="dp_1", charge="ch_1", status="needs_response"):
    return {"id": dispute_id, "object": "dispute", "charge": charge, "payment_intent": "pi_1",
            "amount": 900, "currency": "usd", "reason": "fraudulent", "status": status,
            "created": int(time.time()), "evidence_details": {"due_by": int(time.time()) + 7 * 86400}}
