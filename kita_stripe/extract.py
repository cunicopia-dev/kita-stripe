"""Field extraction from Stripe objects (plain dicts), tolerant of API versions.

Webhook payloads render in the API version set on the webhook endpoint, and
events fetched with the SDK render in the SDK's pinned version. Fields moved
between versions, so each helper checks the new location and the old one:

- invoice.subscription  ->  invoice.parent.subscription_details.subscription (2025+)
- subscription.current_period_end  ->  subscription.items.data[].current_period_end (2025-03+)
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def dig(obj: Any, *path: Any, default: Any = None) -> Any:
    cur = obj
    for key in path:
        if isinstance(cur, dict):
            cur = cur.get(key)
        elif isinstance(cur, list) and isinstance(key, int) and -len(cur) <= key < len(cur):
            cur = cur[key]
        else:
            return default
        if cur is None:
            return default
    return cur


def id_of(value: Any) -> Optional[str]:
    """A Stripe reference is either an ID string or an expanded object."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        return value.get("id")
    return None


def ts(value: Any) -> Optional[datetime]:
    if value in (None, "", 0):
        return None
    return datetime.fromtimestamp(int(value), tz=timezone.utc)


def subscription_items(sub: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = dig(sub, "items", "data", default=[])
    return items if isinstance(items, list) else []


def subscription_price(sub: Dict[str, Any]) -> Dict[str, Any]:
    """The first item's price as a dict (id, product, lookup_key, ...)."""
    items = subscription_items(sub)
    price = dig(items, 0, "price") if items else None
    if isinstance(price, dict):
        return price
    if isinstance(price, str):
        return {"id": price}
    plan = dig(items, 0, "plan") if items else None  # legacy Plan objects
    if isinstance(plan, dict):
        return {"id": plan.get("id"), "product": plan.get("product")}
    return {}


def subscription_period_end(sub: Dict[str, Any]) -> Optional[int]:
    if sub.get("current_period_end"):
        return int(sub["current_period_end"])
    ends = [int(i["current_period_end"]) for i in subscription_items(sub) if i.get("current_period_end")]
    return max(ends) if ends else None


def invoice_subscription_id(invoice: Dict[str, Any]) -> Optional[str]:
    return (
        id_of(invoice.get("subscription"))
        or id_of(dig(invoice, "parent", "subscription_details", "subscription"))
        or id_of(dig(invoice, "lines", "data", 0, "subscription"))
        or id_of(dig(invoice, "lines", "data", 0, "parent", "subscription_item_details", "subscription"))
    )


def client_reference(obj: Dict[str, Any]) -> Optional[str]:
    """The product's user key: client_reference_id, else metadata fallbacks."""
    return (
        obj.get("client_reference_id")
        or dig(obj, "metadata", "client_reference_id")
        or dig(obj, "metadata", "user_id")
    )


def session_email(session: Dict[str, Any]) -> Optional[str]:
    return dig(session, "customer_details", "email") or session.get("customer_email")
