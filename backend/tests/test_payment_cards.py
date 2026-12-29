from decimal import Decimal

import pytest

from app import ledger, stripe_client
from tests.test_api import ALICE, BOB, as_user, aws  # noqa: F401  (fixtures)

VISA = {"id": "pm_visa", "brand": "visa", "last4": "4242", "expMonth": 4, "expYear": 2030}


@pytest.fixture
def customers(monkeypatch):
    made = []
    monkeypatch.setattr(stripe_client, "create_customer", lambda sub, _: made.append(sub) or f"cus_{sub}")
    monkeypatch.setattr(stripe_client, "saved_cards", lambda customer: [VISA] if customer == "cus_alice" else [])
    return made


def test_card_is_saved_on_one_customer_and_shown_at_checkout(as_user, customers, monkeypatch):  # noqa: F811
    checkouts = []
    monkeypatch.setattr(stripe_client, "method_setup", lambda customer, *_: {"url": f"https://checkout.stripe.com/{customer}"})
    monkeypatch.setattr(stripe_client, "create_checkout", lambda **kw: checkouts.append(kw) or {"id": "cs_1", "url": "https://x"})
    alice = as_user(ALICE)
    assert alice.get("/api/payment-cards").json()["cards"] == []
    assert customers == []  # looking doesn't make a customer
    assert alice.post("/api/payment-cards").json()["url"].endswith("cus_alice")
    assert alice.get("/api/payment-cards").json()["cards"] == [VISA]
    assert alice.post("/api/topup", json={"amount": "10", "currency": "USD"}).status_code == 200
    assert checkouts[0]["customer"] == "cus_alice" and customers == ["alice"]
    assert "stripeCustomer" not in alice.get("/api/me").json()["profile"]


def test_only_your_own_card_can_be_removed(as_user, customers, monkeypatch):  # noqa: F811
    removed = []
    monkeypatch.setattr(stripe_client, "forget_card", removed.append)
    monkeypatch.setattr(stripe_client, "method_setup", lambda *_: {"url": "https://x"})
    as_user(ALICE).post("/api/payment-cards")
    bob = as_user(BOB)
    assert bob.post("/api/payment-cards/pm_visa/remove").status_code == 404
    bob.post("/api/payment-cards")
    assert bob.post("/api/payment-cards/pm_visa/remove").status_code == 404 and removed == []
    assert as_user(ALICE).post("/api/payment-cards/pm_visa/remove").json()["cards"] == []
    assert removed == ["pm_visa"]


def test_topup_still_works_when_stripe_makes_no_customer(as_user, monkeypatch):  # noqa: F811
    def refuse(*_):
        raise stripe_client.StripeError("No.", definitive=True)
    checkouts = []
    monkeypatch.setattr(stripe_client, "create_customer", refuse)
    monkeypatch.setattr(stripe_client, "create_checkout", lambda **kw: checkouts.append(kw) or {"id": "cs_1", "url": "https://x"})
    assert as_user(ALICE).post("/api/topup", json={"amount": "10", "currency": "USD"}).status_code == 200
    assert "customer" not in checkouts[0]
    assert "stripeCustomer" not in ledger.get_item("USER#alice", "PROFILE")


def test_checkout_uses_a_customer_or_an_address_never_both(monkeypatch):
    sent = []
    monkeypatch.setattr(stripe_client, "_request", lambda method, path, data=None, **_: sent.append(data) or {"id": "cs", "url": "u"})
    common = {"user_sub": "alice", "email": "alice@example.com", "amount": Decimal(5), "currency": "USD", "origin": "https://x"}
    stripe_client.create_checkout(**common, customer="cus_1")
    stripe_client.create_checkout(**common)
    assert sent[0]["customer"] == "cus_1" and "customer_email" not in sent[0]
    assert sent[1]["customer_email"] == "alice@example.com" and "customer" not in sent[1]
