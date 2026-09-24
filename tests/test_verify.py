"""Signature verification. Uses stripe-python's official signing helper. No DB, no network."""
import json
import time

import pytest
import stripe

from conftest import WEBHOOK_SECRET, checkout_session, event, make_config
from kita_stripe import PayloadError, SignatureError, Webhook, sign_payload, verify_event


def _signed(evt, secret=WEBHOOK_SECRET, timestamp=None):
    body = json.dumps(evt)
    return body, stripe.WebhookSignature.generate_signature_header(body, secret, timestamp)


def test_valid_signature_returns_plain_dict():
    body, sig = _signed(event("checkout.session.completed", checkout_session()))
    evt = verify_event(body, sig, WEBHOOK_SECRET)
    assert type(evt) is dict
    assert type(evt["data"]["object"]) is dict  # never a StripeObject (the 15.x trap)
    assert evt["data"]["object"].get("client_reference_id") == "user_42"


def test_bytes_body_accepted():
    body, sig = _signed(event("checkout.session.completed", checkout_session()))
    assert verify_event(body.encode(), sig, WEBHOOK_SECRET)["type"] == "checkout.session.completed"


def test_tampered_body_rejected():
    body, sig = _signed(event("checkout.session.completed", checkout_session()))
    with pytest.raises(SignatureError):
        verify_event(body.replace("user_42", "user_99"), sig, WEBHOOK_SECRET)


def test_wrong_secret_rejected():
    body, sig = _signed(event("checkout.session.completed", checkout_session()), secret="whsec_other")
    with pytest.raises(SignatureError):
        verify_event(body, sig, WEBHOOK_SECRET)


def test_missing_header_rejected():
    body, _ = _signed(event("checkout.session.completed", checkout_session()))
    with pytest.raises(SignatureError):
        verify_event(body, None, WEBHOOK_SECRET)


def test_missing_secret_rejected():
    body, sig = _signed(event("checkout.session.completed", checkout_session()))
    with pytest.raises(SignatureError):
        verify_event(body, sig, "")


def test_stale_timestamp_rejected():
    body, sig = _signed(event("checkout.session.completed", checkout_session()),
                        timestamp=int(time.time()) - 3600)
    with pytest.raises(SignatureError):
        verify_event(body, sig, WEBHOOK_SECRET, tolerance=300)


def test_signed_non_event_rejected():
    body = json.dumps({"hello": "world"})
    sig = sign_payload(body, WEBHOOK_SECRET)
    with pytest.raises(PayloadError):
        verify_event(body, sig, WEBHOOK_SECRET)


def test_handle_rejects_bad_signature_before_touching_db():
    wh = Webhook(make_config(), api=object())
    body, _ = _signed(event("checkout.session.completed", checkout_session()))
    # conn=None: any DB access would raise, so a 400 proves we stopped early.
    result = wh.handle(None, body, "t=1,v1=deadbeef")
    assert result.status_code == 400 and result.outcome == "invalid"
