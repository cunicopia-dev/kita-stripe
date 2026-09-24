"""Claim-before-process idempotency over kita_webhook_claims.

Lifted from Profitelligence's webhook_claims.py, with one change: the claim
is a single atomic upsert per event. The original deleted every failed claim
in the table on each delivery; this re-claims only the event being delivered
and keeps its history (attempts, last error).

    claim()     INSERT ... ON CONFLICT DO UPDATE ... WHERE failed OR stale.
                Returns the attempt number, or None when the event is
                completed or another worker holds a live claim.
    complete()  status -> completed. Call it in the SAME transaction as the
                state writes, so both land or neither does.
    fail()      status -> failed. The next delivery (Stripe retry, replay,
                reconcile) re-claims it.

Stripe retries a failed delivery for about 3 days. After that, use
scripts/replay_event.py or scripts/reconcile.py.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .config import StripeConfig

PROVIDER = "stripe"


def claim(conn, config: StripeConfig, event_id: str, event_type: str) -> Optional[int]:
    """Try to claim an event. Commits. Returns the attempt number or None."""
    t = config.table("kita_webhook_claims")
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {t} AS c
                (event_id, event_type, provider, status, claimed_at, attempts)
            VALUES (%s, %s, %s, 'processing', now(), 1)
            ON CONFLICT (event_id) DO UPDATE
               SET status = 'processing',
                   claimed_at = now(),
                   completed_at = NULL,
                   error_message = NULL,
                   attempts = c.attempts + 1
             WHERE c.status = 'failed'
                OR (c.status = 'processing'
                    AND c.claimed_at < now() - make_interval(secs => %s))
            RETURNING attempts
            """,
            (event_id, event_type, PROVIDER, config.claim_expiry_seconds),
        )
        row = cur.fetchone()
    conn.commit()
    return row[0] if row else None


def complete(conn, config: StripeConfig, event_id: str) -> None:
    """Mark completed. Does NOT commit: the caller commits with the state writes."""
    t = config.table("kita_webhook_claims")
    with conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {t} SET status = 'completed', completed_at = now()
                 WHERE event_id = %s AND status = 'processing'""",
            (event_id,),
        )


def fail(conn, config: StripeConfig, event_id: str, error: str) -> None:
    """Mark failed so the next delivery retries it. Commits."""
    t = config.table("kita_webhook_claims")
    with conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {t} SET status = 'failed', completed_at = now(), error_message = %s
                 WHERE event_id = %s""",
            ((error or "unknown error")[:1000], event_id),
        )
    conn.commit()


def status(conn, config: StripeConfig, event_id: str) -> Optional[Dict[str, Any]]:
    t = config.table("kita_webhook_claims")
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT event_id, event_type, status, attempts, claimed_at, completed_at, error_message
                  FROM {t} WHERE event_id = %s""",
            (event_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    keys = ("event_id", "event_type", "status", "attempts", "claimed_at", "completed_at", "error_message")
    return dict(zip(keys, row))


def release(conn, config: StripeConfig, event_id: str) -> bool:
    """Delete a claim so the event processes again. For forced replays only. Commits."""
    t = config.table("kita_webhook_claims")
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {t} WHERE event_id = %s", (event_id,))
        deleted = cur.rowcount
    conn.commit()
    return deleted > 0
