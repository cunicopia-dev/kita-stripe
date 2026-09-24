"""The real SDK path against stripe-mock (Stripe's official API mock). No real keys.

stripe-mock answers every call with fixture data and validates request
params against Stripe's OpenAPI spec, so these prove the params we send are
well-formed and that SDK returns reach our code as plain dicts.
Skipped unless STRIPE_MOCK_URL is set (scripts/test-env.sh sets it).
"""
import os

import pytest

from conftest import checkout_session, event, make_config
from kita_stripe import StripeApi, Webhook, create_checkout_session, create_portal_session


@pytest.fixture
def mock_api():
    url = os.environ.get("STRIPE_MOCK_URL")
    if not url:
        pytest.skip("STRIPE_MOCK_URL not set (run scripts/test-env.sh up)")
    return StripeApi(make_config(secret_key="sk_test_123"), base_url=url)


def test_checkout_session_params_accepted(mock_api):
    s = create_checkout_session(mock_api, make_config(), plan="pro_monthly", client_reference_id="user_42",
                                customer_email="buyer@example.test", trial_days=7, idempotency_key="k-1")
    assert type(s) is dict and s["url"] and s["id"].startswith("cs_")


def test_one_time_checkout_params_accepted(mock_api):
    s = create_checkout_session(mock_api, make_config(), price_id="price_lifetime", mode="payment",
                                client_reference_id="user_42", customer_id="cus_123")
    assert type(s) is dict and s["url"]


def test_portal_session_params_accepted(mock_api):
    s = create_portal_session(mock_api, make_config(), customer_id="cus_123")
    assert type(s) is dict and s["url"]


def test_sdk_reads_come_back_as_plain_dicts(mock_api):
    sub = mock_api.retrieve_subscription("sub_123")
    assert type(sub) is dict and type(sub["items"]["data"][0]) is dict
    assert sub.get("status")  # .get() works: the 15.x trap is defused at the boundary
    assert type(mock_api.retrieve_charge("ch_123")) is dict
    assert type(mock_api.retrieve_event("evt_123")) is dict
    assert all(type(e) is dict for e in mock_api.list_events(["checkout.session.completed"], 0))


def test_checkout_completed_end_to_end_through_real_sdk(mock_api, conn, config):
    wh = Webhook(config, api=mock_api)
    result = wh.process(conn, event("checkout.session.completed", checkout_session(sub_id="sub_123")))
    assert result.outcome == "processed", result.body
