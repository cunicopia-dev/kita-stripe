"""The one place kita-stripe touches the stripe-python SDK.

THE 15.x TRAP. As of stripe-python 15.x, StripeObject no longer subclasses
dict. Any `.get()` on an SDK return value falls through to __getattr__ and
raises `AttributeError: get`. Profitelligence's webhooks failed silently for
11 days (2026-08) after an unpinned rebuild pulled 15.x.

The rule here: every SDK return value is converted to plain nested dicts at
this boundary with to_dict(). Everything past this file (extract.py,
state.py, webhook.py) works on plain dicts and never sees a StripeObject.
Keep stripe pinned in requirements.txt and bump it on purpose.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Iterator, Optional

from .config import StripeConfig


def to_dict(obj: Any) -> Any:
    """Normalize a stripe-python return value into plain nested dicts."""
    if obj is None or isinstance(obj, (dict, list, str, int, float, bool)):
        return obj
    for attr in ("to_dict", "to_dict_recursive", "_to_dict_recursive"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            return fn()
    return json.loads(str(obj))


class StripeApi:
    """Thin adapter over stripe.StripeClient that returns plain dicts.

    The webhook handler and the billing helpers only need these calls. Tests
    and offline tools pass their own object with the same method names.
    `base_url` points the client at stripe-mock (http://localhost:12111).
    """

    def __init__(self, config: StripeConfig, *, base_url: Optional[str] = None, client: Any = None):
        if client is None:
            import stripe

            if not config.secret_key:
                raise ValueError("STRIPE_SECRET_KEY must be set")
            kwargs: Dict[str, Any] = {"max_network_retries": 2}
            if config.api_version:
                kwargs["stripe_version"] = config.api_version
            if base_url:
                kwargs["base_addresses"] = {"api": base_url, "files": base_url, "connect": base_url}
            client = stripe.StripeClient(config.secret_key, **kwargs)
        self.client = client

    # --- reads the webhook handler needs ---------------------------------
    def retrieve_subscription(self, subscription_id: str) -> Dict[str, Any]:
        return to_dict(self.client.v1.subscriptions.retrieve(subscription_id))

    def retrieve_charge(self, charge_id: str) -> Dict[str, Any]:
        return to_dict(self.client.v1.charges.retrieve(charge_id))

    # --- reads the ops scripts need ---------------------------------------
    def retrieve_event(self, event_id: str) -> Dict[str, Any]:
        return to_dict(self.client.v1.events.retrieve(event_id))

    def list_events(self, types: Iterable[str], created_gte: int) -> Iterator[Dict[str, Any]]:
        """Every event of these types since created_gte, oldest first."""
        page = self.client.v1.events.list(
            params={"types": list(types), "created": {"gte": created_gte}, "limit": 100}
        )
        events = [to_dict(e) for e in page.auto_paging_iter()]
        events.sort(key=lambda e: (e.get("created", 0), e.get("id", "")))
        return iter(events)

    # --- writes (Checkout + Portal) ---------------------------------------
    def create_checkout_session(self, params: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        options = {"idempotency_key": idempotency_key} if idempotency_key else None
        return to_dict(self.client.v1.checkout.sessions.create(params=params, options=options))

    def create_portal_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return to_dict(self.client.v1.billing_portal.sessions.create(params=params))
