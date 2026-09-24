"""Checkout Sessions and the Customer Portal, for products past Payment Links.

    url = create_checkout_session(api, config, plan="pro_monthly",
                                  client_reference_id=user.id,
                                  customer_email=user.email)["url"]
    url = create_portal_session(api, config, customer_id=cus_id)["url"]

client_reference_id rides on the session AND on the subscription metadata,
so every later subscription event carries the product's user key too.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .config import StripeConfig


def create_checkout_session(
    api,
    config: StripeConfig,
    *,
    client_reference_id: str,
    price_id: Optional[str] = None,
    plan: Optional[str] = None,
    customer_id: Optional[str] = None,
    customer_email: Optional[str] = None,
    mode: str = "subscription",
    quantity: int = 1,
    trial_days: Optional[int] = None,
    allow_promotion_codes: bool = True,
    success_url: Optional[str] = None,
    cancel_url: Optional[str] = None,
    metadata: Optional[Dict[str, str]] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a hosted Checkout Session. Returns the session dict (use ["url"])."""
    if not client_reference_id:
        raise ValueError("client_reference_id is required: it is how the webhook finds your user")
    if not price_id:
        if not plan:
            raise ValueError("pass price_id or plan")
        price_id = config.price_for_plan(plan)
    success_url = success_url or config.success_url
    cancel_url = cancel_url or config.cancel_url
    if not success_url or not cancel_url:
        raise ValueError("set KITA_STRIPE_SUCCESS_URL and KITA_STRIPE_CANCEL_URL (or pass them)")

    meta = {"client_reference_id": client_reference_id, **(metadata or {})}
    params: Dict[str, Any] = {
        "mode": mode,
        "line_items": [{"price": price_id, "quantity": quantity}],
        "client_reference_id": client_reference_id,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata": meta,
        "allow_promotion_codes": allow_promotion_codes,
    }
    if customer_id:
        params["customer"] = customer_id  # reuse: never create a second customer
    elif customer_email:
        params["customer_email"] = customer_email
    if mode == "subscription":
        sub_data: Dict[str, Any] = {"metadata": meta}
        if trial_days:
            sub_data["trial_period_days"] = int(trial_days)
        params["subscription_data"] = sub_data
    elif mode == "payment":
        params["payment_intent_data"] = {"metadata": meta}
    return api.create_checkout_session(params, idempotency_key=idempotency_key)


def create_portal_session(
    api, config: StripeConfig, *, customer_id: str, return_url: Optional[str] = None
) -> Dict[str, Any]:
    """Create a Customer Portal session. Returns the session dict (use ["url"]).

    Turn the portal on first: Dashboard > Settings > Billing > Customer portal.
    """
    if not customer_id:
        raise ValueError("customer_id is required; look it up with state.customer_id_for()")
    return_url = return_url or config.portal_return_url
    if not return_url:
        raise ValueError("set KITA_STRIPE_PORTAL_RETURN_URL (or pass return_url)")
    return api.create_portal_session({"customer": customer_id, "return_url": return_url})
