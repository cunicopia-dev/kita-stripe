"""kita-stripe: Stripe payments for micro-SaaS. Payment Links first, Checkout later.

Framework-agnostic core. Bring a psycopg 3 connection; get back status codes.
"""
from .billing import create_checkout_session, create_portal_session
from .config import StripeConfig
from .sdk import StripeApi, to_dict
from .state import customer_id_for, get_subscription, is_paying
from .verify import PayloadError, SignatureError, sign_payload, verify_event
from .webhook import SUBSCRIBED_EVENTS, EventContext, Webhook, WebhookResult


def connect(config: StripeConfig | None = None):
    """Open a psycopg 3 connection to DATABASE_URL (autocommit off)."""
    import psycopg

    config = config or StripeConfig()
    if not config.database_url:
        raise ValueError("DATABASE_URL must be set")
    return psycopg.connect(config.database_url)


__all__ = [
    "StripeConfig", "StripeApi", "Webhook", "WebhookResult", "EventContext",
    "SUBSCRIBED_EVENTS", "verify_event", "sign_payload", "SignatureError",
    "PayloadError", "to_dict", "is_paying", "get_subscription", "customer_id_for",
    "create_checkout_session", "create_portal_session", "connect",
]
