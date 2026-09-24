"""Webhook processing against a real (throwaway) Postgres: idempotency, retry, state."""
import json

import stripe

from conftest import (WEBHOOK_SECRET, apply_schema, checkout_session, dispute, event,
                      invoice, subscription)
from kita_stripe import Webhook, get_subscription, is_paying
from kita_stripe import claims


def _claim_row(conn, config, event_id):
    row = claims.status(conn, config, event_id)
    conn.rollback()
    return row


def _paying(conn, config, **kw):
    ok = is_paying(conn, config, **kw)
    conn.rollback()
    return ok


def _sub(conn, config, **kw):
    row = get_subscription(conn, config, **kw)
    conn.rollback()
    return row


# --- idempotency -----------------------------------------------------------

def test_same_event_twice_is_handled_once(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    wh = Webhook(config, api=api)
    evt = event("checkout.session.completed", checkout_session())

    first = wh.process(conn, evt)
    second = wh.process(conn, evt)

    assert (first.status_code, first.outcome) == (200, "processed")
    assert (second.status_code, second.outcome) == (200, "duplicate")
    assert api.calls == [("retrieve_subscription", "sub_1")]  # handler body ran once
    row = _claim_row(conn, config, evt["id"])
    assert row["status"] == "completed" and row["attempts"] == 1


def test_same_http_delivery_twice_is_handled_once(conn, config, api):
    """The full HTTP path: raw body + Stripe-Signature, delivered twice."""
    api.subscriptions["sub_1"] = subscription()
    wh = Webhook(config, api=api)
    body = json.dumps(event("checkout.session.completed", checkout_session()))
    sig = stripe.WebhookSignature.generate_signature_header(body, WEBHOOK_SECRET)

    assert wh.handle(conn, body, sig).outcome == "processed"
    assert wh.handle(conn, body, sig).outcome == "duplicate"
    assert len(api.calls) == 1
    assert _paying(conn, config, client_reference_id="user_42")


def test_live_claim_elsewhere_is_a_duplicate(conn, config, api):
    """Two workers, one event: the second sees a fresh 'processing' claim and backs off."""
    evt = event("customer.subscription.updated", subscription())
    assert claims.claim(conn, config, evt["id"], evt["type"]) == 1  # worker A, still running
    result = Webhook(config, api=api).process(conn, evt)             # worker B
    assert result.outcome == "duplicate"
    assert _sub(conn, config, customer_id="cus_1") is None


# --- failed claim retries --------------------------------------------------

def test_failed_claim_retries_and_succeeds(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    api.fail_next = 1  # Stripe API down on the first delivery
    failures = []
    wh = Webhook(config, api=api, on_failure=lambda e, exc: failures.append((e["id"], str(exc))))
    evt = event("checkout.session.completed", checkout_session())

    first = wh.process(conn, evt)
    assert (first.status_code, first.outcome) == (500, "failed")  # 5xx: Stripe will retry
    row = _claim_row(conn, config, evt["id"])
    assert row["status"] == "failed" and "simulated Stripe API outage" in row["error_message"]
    assert failures and failures[0][0] == evt["id"]
    assert _sub(conn, config, client_reference_id="user_42") is None  # nothing half-written

    second = wh.process(conn, evt)  # Stripe's retry
    assert (second.status_code, second.outcome) == (200, "processed")
    row = _claim_row(conn, config, evt["id"])
    assert row["status"] == "completed" and row["attempts"] == 2 and row["error_message"] is None
    assert _paying(conn, config, client_reference_id="user_42")

    assert wh.process(conn, evt).outcome == "duplicate"  # and never again


def test_failing_hook_rolls_back_state_then_retries(conn, config, api):
    """Hooks share the claim's transaction: a hook failure un-writes the built-in state."""
    api.subscriptions["sub_1"] = subscription()
    calls = {"n": 0}

    def provision(ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("provisioning service down")
        with ctx.conn.cursor() as cur:
            cur.execute("SELECT 1")

    wh = Webhook(config, api=api, hooks={"checkout.session.completed": provision})
    evt = event("checkout.session.completed", checkout_session())
    assert wh.process(conn, evt).outcome == "failed"
    assert _sub(conn, config, client_reference_id="user_42") is None
    assert wh.process(conn, evt).outcome == "processed"
    assert calls["n"] == 2


def test_stale_processing_claim_is_reclaimed(conn, config, api):
    """A worker that died mid-event (Lambda timeout) leaves 'processing'; it expires."""
    api.subscriptions["sub_1"] = subscription()
    evt = event("checkout.session.completed", checkout_session())
    claims.claim(conn, config, evt["id"], evt["type"])
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {config.table('kita_webhook_claims')} "
                    "SET claimed_at = now() - interval '10 minutes' WHERE event_id = %s", (evt["id"],))
    conn.commit()
    result = Webhook(config, api=api).process(conn, evt)
    assert result.outcome == "processed" and result.body["attempt"] == 2


# --- subscription state ----------------------------------------------------

def test_lifecycle_paying_cancel_pending_then_ended(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    wh = Webhook(config, api=api)

    wh.process(conn, event("checkout.session.completed", checkout_session(), created=100))
    row = _sub(conn, config, client_reference_id="user_42")
    assert row["status"] == "active" and row["plan"] == "pro_monthly"
    assert row["customer_email"] == "buyer@example.test"
    assert _paying(conn, config, email="BUYER@example.test")  # email lookup is case-insensitive

    wh.process(conn, event("customer.subscription.updated",
                           subscription(cancel_at_period_end=True), created=200))
    row = _sub(conn, config, customer_id="cus_1")
    assert row["cancel_at_period_end"] is True
    assert _paying(conn, config, client_reference_id="user_42")  # paid through period end

    wh.process(conn, event("customer.subscription.deleted", subscription(status="canceled"), created=300))
    assert not _paying(conn, config, client_reference_id="user_42")
    assert _sub(conn, config, client_reference_id="user_42")["client_reference_id"] == "user_42"


def test_out_of_order_events_do_not_resurrect(conn, config, api):
    wh = Webhook(config, api=api)
    wh.process(conn, event("customer.subscription.deleted", subscription(status="canceled"), created=300))
    wh.process(conn, event("customer.subscription.updated", subscription(status="active"), created=200))
    assert _sub(conn, config, customer_id="cus_1")["status"] == "canceled"


def test_subscription_event_before_checkout_then_identity_fills_in(conn, config, api):
    api.subscriptions["sub_1"] = subscription()
    wh = Webhook(config, api=api)
    wh.process(conn, event("customer.subscription.updated", subscription(), created=100))
    assert _sub(conn, config, client_reference_id="user_42") is None  # no identity yet
    wh.process(conn, event("checkout.session.completed", checkout_session(), created=100))
    assert _paying(conn, config, client_reference_id="user_42")


def test_client_reference_from_subscription_metadata(conn, config, api):
    """Checkout Sessions made by billing.py copy client_reference_id onto subscription metadata."""
    wh = Webhook(config, api=api)
    wh.process(conn, event("customer.subscription.updated",
                           subscription(metadata={"client_reference_id": "user_7"})))
    assert _paying(conn, config, client_reference_id="user_7")


def test_invoice_paid_records_payment(conn, config, api):
    api.subscriptions["sub_1"] = subscription(new_shape=False)
    wh = Webhook(config, api=api)
    result = wh.process(conn, event("invoice.payment_succeeded", invoice(new_shape=True)))
    assert result.outcome == "processed"
    row = _sub(conn, config, customer_id="cus_1")
    assert row["latest_invoice_id"] == "in_2" and row["last_amount_paid"] == 900
    assert row["last_paid_at"] is not None and row["current_period_end"] is not None


def test_unmapped_price_still_records(conn, config, api):
    wh = Webhook(config, api=api)
    wh.process(conn, event("customer.subscription.updated", subscription(price="price_unknown")))
    row = _sub(conn, config, customer_id="cus_1")
    assert row["price_id"] == "price_unknown" and row["plan"] is None and row["status"] == "active"


def test_one_time_checkout_is_left_to_hooks(conn, config, api):
    seen = []
    wh = Webhook(config, api=api, hooks={"checkout.session.completed": lambda ctx: seen.append(ctx.obj["id"])})
    result = wh.process(conn, event("checkout.session.completed", checkout_session(mode="payment")))
    assert result.outcome == "processed" and seen == ["cs_1"] and api.calls == []


def test_dispute_created_then_closed(conn, config, api):
    api.charges["ch_1"] = {"id": "ch_1", "object": "charge", "customer": "cus_1"}
    wh = Webhook(config, api=api)
    wh.process(conn, event("charge.dispute.created", dispute(), created=100))
    wh.process(conn, event("charge.dispute.closed", dispute(status="lost"), created=200))
    with conn.cursor() as cur:
        cur.execute(f"SELECT customer_id, status, closed_at FROM {config.table('kita_stripe_disputes')}")
        customer_id, status, closed_at = cur.fetchone()
    conn.rollback()
    assert (customer_id, status) == ("cus_1", "lost") and closed_at is not None


def test_unsubscribed_event_is_ignored_without_a_claim(conn, config, api):
    evt = event("customer.created", {"id": "cus_1", "object": "customer"})
    result = Webhook(config, api=api).process(conn, evt)
    assert (result.status_code, result.outcome) == (200, "ignored")
    assert _claim_row(conn, config, evt["id"]) is None


# --- schema ----------------------------------------------------------------

def test_schema_is_idempotent(conn, schema):
    apply_schema(conn, schema)
    apply_schema(conn, schema)


def test_schema_applies_on_top_of_kita_db_claims_table(db_url):
    """kita-db already defines kita_webhook_claims without `attempts`. We must coexist."""
    import uuid

    import psycopg

    name = "t_kitadb_" + uuid.uuid4().hex[:8]
    with psycopg.connect(db_url) as c:
        c.execute(f"CREATE SCHEMA {name}")
        c.execute(f"""CREATE TABLE {name}.kita_webhook_claims (
            event_id varchar(255) NOT NULL, event_type varchar(100) NOT NULL,
            provider varchar(50) NOT NULL, claimed_at timestamptz DEFAULT now() NOT NULL,
            completed_at timestamptz, status varchar(50) DEFAULT 'processing' NOT NULL,
            error_message text, raw_event_type varchar(100),
            CONSTRAINT valid_status CHECK (status IN ('processing','completed','failed')))""")
        c.execute(f"ALTER TABLE ONLY {name}.kita_webhook_claims "
                  "ADD CONSTRAINT kita_webhook_claims_pkey PRIMARY KEY (event_id)")
        c.commit()
        try:
            apply_schema(c, name)
            from conftest import make_config
            cfg = make_config(name)
            assert claims.claim(c, cfg, "evt_kitadb", "customer.subscription.updated") == 1
            assert claims.claim(c, cfg, "evt_kitadb", "customer.subscription.updated") is None
        finally:
            c.rollback()
            c.execute(f"DROP SCHEMA {name} CASCADE")
            c.commit()
