"""The subscription-state table: writes (webhook side) and reads (product side).

The product's one question is "is this customer paying?":

    from kita_stripe import is_paying
    if is_paying(conn, config, client_reference_id=user.id): ...

Writes are upserts guarded by event.created, because Stripe does not deliver
events in order. Identity columns (client_reference_id, email) fill in
whenever they arrive and are never cleared; state columns change only when
the incoming event is at least as new as the last one applied.

Write helpers never commit (the webhook commits them with the claim). Read
helpers never commit or roll back: the caller owns its transaction.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from . import extract as x
from .config import StripeConfig

_SUB_COLS = (
    "subscription_id", "customer_id", "client_reference_id", "customer_email",
    "price_id", "product_id", "plan", "status", "cancel_at_period_end",
    "current_period_end", "canceled_at", "ended_at", "latest_invoice_id",
    "last_paid_at", "last_amount_paid", "currency", "last_event_created",
    "last_event_id", "created_at", "updated_at",
)


def upsert_subscription(
    conn,
    config: StripeConfig,
    sub: Dict[str, Any],
    *,
    event_created: int,
    event_id: Optional[str],
    client_reference_id: Optional[str] = None,
    customer_email: Optional[str] = None,
) -> None:
    """Upsert one subscription from a plain-dict Stripe Subscription. No commit."""
    price = x.subscription_price(sub)
    price_id = price.get("id")
    plan = config.plans.get(price_id or "") or price.get("lookup_key")
    t = config.table("kita_stripe_subscriptions")
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {t} AS s (
                subscription_id, customer_id, client_reference_id, customer_email,
                price_id, product_id, plan, status, cancel_at_period_end,
                current_period_end, canceled_at, ended_at, latest_invoice_id,
                currency, last_event_created, last_event_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (subscription_id) DO UPDATE SET
                client_reference_id = COALESCE(s.client_reference_id, EXCLUDED.client_reference_id),
                customer_email      = COALESCE(EXCLUDED.customer_email, s.customer_email),
                customer_id         = EXCLUDED.customer_id,
                price_id             = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.price_id ELSE s.price_id END,
                product_id           = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.product_id ELSE s.product_id END,
                plan                 = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.plan ELSE s.plan END,
                status               = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.status ELSE s.status END,
                cancel_at_period_end = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.cancel_at_period_end ELSE s.cancel_at_period_end END,
                current_period_end   = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.current_period_end ELSE s.current_period_end END,
                canceled_at          = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.canceled_at ELSE s.canceled_at END,
                ended_at             = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.ended_at ELSE s.ended_at END,
                latest_invoice_id    = COALESCE(EXCLUDED.latest_invoice_id, s.latest_invoice_id),
                currency             = COALESCE(EXCLUDED.currency, s.currency),
                last_event_id        = CASE WHEN EXCLUDED.last_event_created >= s.last_event_created THEN EXCLUDED.last_event_id ELSE s.last_event_id END,
                last_event_created   = GREATEST(s.last_event_created, EXCLUDED.last_event_created),
                updated_at           = now()
            """,
            (
                sub["id"],
                x.id_of(sub.get("customer")),
                client_reference_id or x.client_reference(sub),
                customer_email,
                price_id,
                x.id_of(price.get("product")),
                plan,
                sub.get("status") or "unknown",
                bool(sub.get("cancel_at_period_end")),
                x.ts(x.subscription_period_end(sub)),
                x.ts(sub.get("canceled_at")),
                x.ts(sub.get("ended_at")),
                x.id_of(sub.get("latest_invoice")),
                (sub.get("currency") or price.get("currency") or None),
                int(event_created or 0),
                event_id,
            ),
        )


def record_payment(conn, config: StripeConfig, subscription_id: str, invoice: Dict[str, Any]) -> None:
    """Stamp the latest paid invoice onto the subscription row. No commit."""
    t = config.table("kita_stripe_subscriptions")
    paid_at = x.dig(invoice, "status_transitions", "paid_at") or invoice.get("created")
    with conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE {t} SET
                latest_invoice_id = %s,
                last_paid_at      = GREATEST(COALESCE(last_paid_at, 'epoch'::timestamptz), %s),
                last_amount_paid  = %s,
                currency          = COALESCE(%s, currency),
                updated_at        = now()
             WHERE subscription_id = %s
            """,
            (invoice.get("id"), x.ts(paid_at), invoice.get("amount_paid"), invoice.get("currency"), subscription_id),
        )


def upsert_dispute(
    conn, config: StripeConfig, dispute: Dict[str, Any], *, customer_id: Optional[str], event_created: int
) -> None:
    """Upsert one dispute. Newer events win on status. No commit."""
    closed = dispute.get("status") in ("won", "lost", "warning_closed", "prevented")
    t = config.table("kita_stripe_disputes")
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {t} AS d (
                dispute_id, charge_id, payment_intent_id, customer_id, amount, currency,
                reason, status, evidence_due_by, opened_at, closed_at, last_event_created
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dispute_id) DO UPDATE SET
                customer_id        = COALESCE(d.customer_id, EXCLUDED.customer_id),
                status             = CASE WHEN EXCLUDED.last_event_created >= d.last_event_created THEN EXCLUDED.status ELSE d.status END,
                reason             = COALESCE(EXCLUDED.reason, d.reason),
                evidence_due_by    = COALESCE(EXCLUDED.evidence_due_by, d.evidence_due_by),
                closed_at          = COALESCE(d.closed_at, EXCLUDED.closed_at),
                last_event_created = GREATEST(d.last_event_created, EXCLUDED.last_event_created),
                updated_at         = now()
            """,
            (
                dispute["id"],
                x.id_of(dispute.get("charge")),
                x.id_of(dispute.get("payment_intent")),
                customer_id,
                dispute.get("amount"),
                dispute.get("currency"),
                dispute.get("reason"),
                dispute.get("status") or "unknown",
                x.ts(x.dig(dispute, "evidence_details", "due_by")),
                x.ts(dispute.get("created")),
                x.ts(event_created) if closed else None,
                int(event_created or 0),
            ),
        )


# ---------------------------------------------------------------------------
# Reads: what the product calls
# ---------------------------------------------------------------------------

def _lookup_clause(client_reference_id, customer_id, email):
    if client_reference_id:
        return "client_reference_id = %s", client_reference_id
    if customer_id:
        return "customer_id = %s", customer_id
    if email:
        return "lower(customer_email) = lower(%s)", email
    raise ValueError("pass one of client_reference_id, customer_id, email")


def get_subscription(
    conn,
    config: StripeConfig,
    *,
    client_reference_id: Optional[str] = None,
    customer_id: Optional[str] = None,
    email: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The customer's most relevant subscription: a paying one first, then the newest."""
    where, arg = _lookup_clause(client_reference_id, customer_id, email)
    t = config.table("kita_stripe_subscriptions")
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT {", ".join(_SUB_COLS)} FROM {t} WHERE {where}
                 ORDER BY (status = ANY(%s)) DESC, current_period_end DESC NULLS LAST, updated_at DESC
                 LIMIT 1""",
            (arg, list(config.paying_statuses)),
        )
        row = cur.fetchone()
    return dict(zip(_SUB_COLS, row)) if row else None


def is_paying(
    conn,
    config: StripeConfig,
    *,
    client_reference_id: Optional[str] = None,
    customer_id: Optional[str] = None,
    email: Optional[str] = None,
) -> bool:
    """True when any of the customer's subscriptions has a paying status.

    cancel_at_period_end=True still counts: they paid through the period end,
    and customer.subscription.deleted flips the status when it arrives.
    """
    sub = get_subscription(conn, config, client_reference_id=client_reference_id,
                           customer_id=customer_id, email=email)
    return bool(sub and sub["status"] in config.paying_statuses)


def customer_id_for(conn, config: StripeConfig, client_reference_id: str) -> Optional[str]:
    """The Stripe customer behind a product user, for Portal and repeat Checkout."""
    sub = get_subscription(conn, config, client_reference_id=client_reference_id)
    return sub["customer_id"] if sub else None
