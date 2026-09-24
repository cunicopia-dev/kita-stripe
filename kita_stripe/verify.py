"""Stripe-Signature verification.

Verify against the RAW request body, byte for byte. Any framework that parses
and re-serializes JSON first (or an API Gateway that base64-encodes the body)
breaks the signature. After verification the payload is parsed with
json.loads, so the event is a plain dict (see sdk.py for why that matters).
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional, Union


class SignatureError(Exception):
    """Missing, malformed, stale, or wrong Stripe-Signature header."""


class PayloadError(Exception):
    """The body is not a Stripe event."""


def verify_event(
    payload: Union[bytes, str],
    sig_header: Optional[str],
    secret: str,
    tolerance: int = 300,
) -> Dict[str, Any]:
    """Return the verified event as a plain dict, or raise SignatureError/PayloadError."""
    import stripe

    if not secret:
        raise SignatureError("STRIPE_WEBHOOK_SECRET is not configured")
    if not sig_header:
        raise SignatureError("missing Stripe-Signature header")
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as e:
            raise PayloadError(f"body is not UTF-8: {e}") from e
    try:
        stripe.WebhookSignature.verify_header(payload, sig_header, secret, tolerance)
    except stripe.SignatureVerificationError as e:
        raise SignatureError(str(e)) from e
    try:
        event = json.loads(payload)
    except ValueError as e:
        raise PayloadError(f"body is not JSON: {e}") from e
    if not isinstance(event, dict) or event.get("object") != "event" or not event.get("id"):
        raise PayloadError("body is not a Stripe event object")
    return event


def sign_payload(payload: str, secret: str, timestamp: Optional[int] = None) -> str:
    """Build a Stripe-Signature header for a body. For tests and replay only.

    Wraps stripe-python's official helper, WebhookSignature.generate_signature_header.
    """
    import stripe

    return stripe.WebhookSignature.generate_signature_header(payload, secret, timestamp)
