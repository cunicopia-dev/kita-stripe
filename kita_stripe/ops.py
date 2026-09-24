"""Operations: replay one stuck event, reconcile a window, inspect a claim.

All three fetch events from the Stripe API (GET /v1/events), which is
authenticated by the secret key, so no signature is needed to process them
in-process. Every path goes through Webhook.process and the claims table, so
running any of them twice, or alongside live webhooks, is safe.

Stripe keeps events for 30 days and retries a failed delivery for about 3.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from . import claims
from .config import StripeConfig
from .verify import sign_payload
from .webhook import SUBSCRIBED_EVENTS, Webhook, WebhookResult


def replay(
    conn,
    wh: Webhook,
    event_id: Optional[str] = None,
    *,
    event: Optional[Dict[str, Any]] = None,
    force: bool = False,
) -> WebhookResult:
    """Process one event in-process. force=True releases a completed claim first."""
    if event is None:
        if not event_id:
            raise ValueError("pass event_id or event")
        event = wh.api.retrieve_event(event_id)
    if force:
        claims.release(conn, wh.config, event["id"])
    return wh.process(conn, event)


def post_signed(url: str, event: Dict[str, Any], webhook_secret: str, timeout: int = 30) -> tuple:
    """Deliver an event to a live endpoint the way Stripe does: signed raw body.

    Use when the handler runs somewhere you cannot reach with a DB connection
    (a Lambda in a VPC). Returns (status_code, body_text).
    """
    body = json.dumps(event)
    req = urllib.request.Request(
        url,
        data=body.encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Stripe-Signature": sign_payload(body, webhook_secret)},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-supplied URL
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def reconcile(conn, wh: Webhook, *, since_seconds: int, dry_run: bool = False) -> Dict[str, List[str]]:
    """Walk every subscribed event in the window; process any not yet completed.

    This is the safety net under webhooks (it would have caught
    Profitelligence's 11-day silent outage on the first run) and the whole
    integration for a cron box with no public HTTP endpoint.
    Returns {"processed": [...], "failed": [...], "missing": [...], "done": [...]}.
    """
    out: Dict[str, List[str]] = {"processed": [], "failed": [], "missing": [], "done": []}
    created_gte = int(time.time()) - int(since_seconds)
    for event in wh.api.list_events(SUBSCRIBED_EVENTS, created_gte):
        row = claims.status(conn, wh.config, event["id"])
        conn.rollback()
        if row and row["status"] == "completed":
            out["done"].append(event["id"])
            continue
        if dry_run:
            out["missing"].append(event["id"])
            continue
        result = wh.process(conn, event)
        if result.outcome == "failed":
            out["failed"].append(event["id"])
        elif result.outcome == "processed":
            out["processed"].append(event["id"])
        else:  # a live claim held by a webhook delivery right now
            out["done"].append(event["id"])
    return out


def claim_status(conn, config: StripeConfig, event_id: str) -> Optional[Dict[str, Any]]:
    row = claims.status(conn, config, event_id)
    conn.rollback()
    return row
