"""The stripe-python 15.x trap, pinned down. No DB, no network."""
import pytest
import stripe

from conftest import invoice, subscription
from kita_stripe import extract as x
from kita_stripe import to_dict


def test_pinned_sdk_is_15x():
    assert stripe.VERSION.startswith("15."), "bump deliberately: re-run this suite on the new major"


def test_stripe_object_is_not_a_dict_and_get_breaks():
    obj = stripe.StripeObject.construct_from(subscription(), "sk_test_123")
    assert not isinstance(obj, dict)
    with pytest.raises(AttributeError):
        obj.get("status")  # the exact failure that broke Profitelligence
    assert obj["status"] == "active" and obj.status == "active"  # subscript + attribute still work


def test_to_dict_normalizes_recursively():
    obj = stripe.StripeObject.construct_from(subscription(), "sk_test_123")
    d = to_dict(obj)
    assert type(d) is dict
    assert type(d["items"]["data"][0]["price"]) is dict
    assert x.subscription_price(d)["id"] == "price_pro_monthly"


def test_to_dict_passes_plain_values_through():
    d = {"a": 1}
    assert to_dict(d) is d and to_dict(None) is None


def test_invoice_subscription_id_both_api_shapes():
    assert x.invoice_subscription_id(invoice(new_shape=True)) == "sub_1"
    assert x.invoice_subscription_id(invoice(new_shape=False)) == "sub_1"
    assert x.invoice_subscription_id({"id": "in_x"}) is None


def test_period_end_both_api_shapes():
    assert x.subscription_period_end(subscription(period_end=1900000000, new_shape=True)) == 1900000000
    assert x.subscription_period_end(subscription(period_end=1900000000, new_shape=False)) == 1900000000


def test_id_of_handles_expanded_objects():
    assert x.id_of("cus_1") == "cus_1"
    assert x.id_of({"id": "cus_1", "object": "customer"}) == "cus_1"
    assert x.id_of(None) is None
