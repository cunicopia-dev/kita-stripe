"""The webhook handler: verify, claim, apply, complete. Framework-agnostic.

    wh = Webhook(config)                              # StripeApi built lazily
    result = wh.handle(conn, raw_body, sig_header)    # HTTP runtimes
    result = wh.process(conn, event_dict)             # replay, reconcile, cron
    return result.status_code, result.body

Flow for one event:

    verify signature  --bad-->  400 (Stripe retries; fix the secret)
    not subscribed    ------->  200 ignored (no claim row)
    claim             --no--->  200 duplicate (completed, or a live claim elsewhere)
    handler + hooks + complete, in ONE transaction
                      --ok--->  200 processed
                      --raise-> rollback, fail(), on_failure(), 500 (Stripe retries)

A failure returns 500, not 400, and logs at ERROR. The Profitelligence
handler returned 400 on failure, so Lambda's Errors metric stayed at 0 for 11
days while webhooks failed. Wire on_failure to something that pages you.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

from . import claims
from . import extract as x
from . import state
from .config import StripeConfig
from .verify import PayloadError, SignatureError, verify_event

log = logging.getLogger("kita_stripe")

# The six event types to subscribe the webhook endpoint to. Nothing else.
SUBSCRIBED_EVENTS = (
    "checkout.session.completed",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "invoice.payment_succeeded",
    "charge.dispute.created",
    "charge.dispute.closed",
)
# Also accepted if an endpoint sends them; not needed in the subscription list.
_ALIASES = {"invoice.paid": "invoice.payment_succeeded"}


@dataclass
class EventContext:
    """What a handler or hook gets. Writes through conn join the claim's transaction."""

    conn: Any
    config: StripeConfig
    api: Any
    event: Dict[str, Any]
    attempt: int = 1
    notes: Dict[str, Any] = field(default_factory=dict)

    @property
    def obj(self) -> Dict[str, Any]:
        return self.event["data"]["object"]


Hook = Callable[[EventContext], None]


@dataclass
class WebhookResult:
    status_code: int
    outcome: str  # processed | duplicate | ignored | invalid | failed
    body: Dict[str, Any]


class Webhook:
    def __init__(
        self,
        config: Optional[StripeConfig] = None,
        *,
        api: Any = None,
        hooks: Optional[Dict[str, Union[Hook, List[Hook]]]] = None,
        on_failure: Optional[Callable[[Dict[str, Any], BaseException], None]] = None,
    ):
        """
        hooks: {event_type: fn or [fn, ...]} run after the built-in handler,
            inside the same transaction. Use "*" for every subscribed event.
            Hooks must be idempotent: a stale-claim reclaim can run one twice.
        on_failure: called outside the transaction with (event, exception)
            when processing fails. Alert from here. Its own errors are logged
            and swallowed.
        """
        self.config = config or StripeConfig()
        self._api = api
        self.hooks: Dict[str, List[Hook]] = {}
        for key, fns in (hooks or {}).items():
            self.hooks[key] = list(fns) if isinstance(fns, (list, tuple)) else [fns]
        self.on_failure = on_failure
        self._handlers: Dict[str, Callable[[EventContext], None]] = {
            "checkout.session.completed": _checkout_completed,
            "customer.subscription.updated": _subscription_changed,
            "customer.subscription.deleted": _subscription_changed,
            "invoice.payment_succeeded": _invoice_paid,
            "charge.dispute.created": _dispute,
            "charge.dispute.closed": _dispute,
        }

    @property
    def api(self):
        if self._api is None:
            from .sdk import StripeApi

            self._api = StripeApi(self.config)
        return self._api

    # ------------------------------------------------------------------
    def handle(self, conn, payload: Union[bytes, str], sig_header: Optional[str]) -> WebhookResult:
        """Verify a raw HTTP delivery, then process it."""
        try:
            event = verify_event(payload, sig_header, self.config.webhook_secret,
                                 self.config.signature_tolerance)
        except SignatureError as e:
            log.warning("stripe webhook rejected: bad signature: %s", e)
            return WebhookResult(400, "invalid", {"error": "invalid_signature"})
        except PayloadError as e:
            log.warning("stripe webhook rejected: bad payload: %s", e)
            return WebhookResult(400, "invalid", {"error": "invalid_payload"})
        return self.process(conn, event)

    def process(self, conn, event: Dict[str, Any]) -> WebhookResult:
        """Process a trusted event dict (already verified, or fetched from the API)."""
        event_id = event.get("id")
        event_type = _ALIASES.get(event.get("type", ""), event.get("type", ""))
        base = {"event_id": event_id, "type": event.get("type")}

        handler = self._handlers.get(event_type)
        if handler is None:
            log.info("stripe event %s (%s) ignored: not subscribed", event_id, event_type)
            return WebhookResult(200, "ignored", {**base, "handled": False, "reason": "unsubscribed_type"})

        try:
            attempt = claims.claim(conn, self.config, event_id, event.get("type", event_type))
        except Exception as e:  # noqa: BLE001 - database down: let Stripe retry
            conn.rollback()
            log.error("stripe event %s (%s) could not be claimed: %s", event_id, event_type, e, exc_info=True)
            self._alert(event, e)
            return WebhookResult(500, "failed", {**base, "handled": False, "error": "claim_failed"})
        if attempt is None:
            log.info("stripe event %s (%s) skipped: duplicate", event_id, event_type)
            return WebhookResult(200, "duplicate", {**base, "handled": False, "reason": "duplicate"})

        ctx = EventContext(conn=conn, config=self.config, api=self.api, event=event, attempt=attempt)
        try:
            handler(ctx)
            for hook in self.hooks.get(event_type, []) + self.hooks.get("*", []):
                hook(ctx)
            claims.complete(conn, self.config, event_id)
            conn.commit()
        except Exception as e:  # noqa: BLE001 - every failure must release the claim
            conn.rollback()
            log.error("stripe event %s (%s) failed on attempt %s: %s",
                      event_id, event_type, attempt, e, exc_info=True)
            try:
                claims.fail(conn, self.config, event_id, f"{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                log.exception("could not mark stripe event %s failed", event_id)
            self._alert(event, e)
            return WebhookResult(500, "failed", {**base, "handled": False, "error": "processing_failed"})

        log.info("stripe event %s (%s) processed on attempt %s", event_id, event_type, attempt)
        return WebhookResult(200, "processed", {**base, "handled": True, "attempt": attempt, **ctx.notes})

    def _alert(self, event: Dict[str, Any], error: BaseException) -> None:
        if not self.on_failure:
            return
        try:
            self.on_failure(event, error)
        except Exception:  # noqa: BLE001
            log.exception("on_failure hook raised")


# ----------------------------------------------------------------------
# Built-in handlers. Plain dicts in, state upserts out. No commits here.
# ----------------------------------------------------------------------

def _checkout_completed(ctx: EventContext) -> None:
    session = ctx.obj
    if session.get("mode") != "subscription":
        # One-time payments (mode=payment) have no subscription row. Provision
        # them from a hook on checkout.session.completed.
        ctx.notes["note"] = f"mode={session.get('mode')}: no subscription state; use a hook"
        return
    sub_id = x.id_of(session.get("subscription"))
    if not sub_id:
        raise ValueError("checkout.session.completed in subscription mode has no subscription")
    sub = ctx.api.retrieve_subscription(sub_id)
    state.upsert_subscription(
        ctx.conn, ctx.config, sub,
        event_created=ctx.event.get("created", 0),
        event_id=ctx.event.get("id"),
        client_reference_id=x.client_reference(session),
        customer_email=x.session_email(session),
    )
    ctx.notes["subscription_id"] = sub_id


def _subscription_changed(ctx: EventContext) -> None:
    sub = ctx.obj
    state.upsert_subscription(
        ctx.conn, ctx.config, sub,
        event_created=ctx.event.get("created", 0),
        event_id=ctx.event.get("id"),
    )
    ctx.notes["subscription_id"] = sub.get("id")


def _invoice_paid(ctx: EventContext) -> None:
    invoice = ctx.obj
    sub_id = x.invoice_subscription_id(invoice)
    if not sub_id:
        ctx.notes["note"] = "invoice has no subscription; use a hook"
        return
    # Re-fetch so period end and status are current even if this invoice
    # arrives before checkout.session.completed.
    sub = ctx.api.retrieve_subscription(sub_id)
    state.upsert_subscription(
        ctx.conn, ctx.config, sub,
        event_created=ctx.event.get("created", 0),
        event_id=ctx.event.get("id"),
        customer_email=invoice.get("customer_email"),
    )
    state.record_payment(ctx.conn, ctx.config, sub_id, invoice)
    ctx.notes["subscription_id"] = sub_id


def _dispute(ctx: EventContext) -> None:
    dispute = ctx.obj
    charge = dispute.get("charge")
    customer_id = x.id_of(charge.get("customer")) if isinstance(charge, dict) else None
    if customer_id is None and x.id_of(charge):
        customer_id = x.id_of(ctx.api.retrieve_charge(x.id_of(charge)).get("customer"))
    state.upsert_dispute(ctx.conn, ctx.config, dispute, customer_id=customer_id,
                         event_created=ctx.event.get("created", 0))
    ctx.notes["dispute_id"] = dispute.get("id")
