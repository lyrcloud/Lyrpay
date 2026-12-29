from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app import ledger, main, stripe_client, topup_methods
from tests.test_api import ALICE, BOB, as_user, aws  # noqa: F401  (fixtures)

KEY = "11111111-2222-3333-4444-555555555555"
VISA = {"id": "pm_visa", "brand": "visa", "last4": "4242", "expMonth": 4, "expYear": 2030}
REDIRECT = {"redirect_to_url": {"url": "https://hooks.stripe.com/check"}}


class Stripe:
    """Payments as Stripe would hold them; `next` is what confirming one leads to."""
    def __init__(self):
        self.intents, self.keys, self.charged, self.next, self.error, self.lost = {}, {}, [], "succeeded", None, False

    def create(self, *, customer, method, kind, user_sub, amount, currency, credit, coupon, key):
        if key not in self.keys:
            ref = f"pi_{len(self.intents) + 1}"
            self.keys[key] = ref
            self.intents[ref] = {"id": ref, "status": "requires_confirmation", "kind": kind, "charge": (amount, currency), "metadata": {
                "user": user_sub, "purpose": stripe_client.ONE_TAP, "credit_currency": credit[0], "credit_amount": str(credit[1])}}
        return dict(self.intents[self.keys[key]])

    def confirm(self, ref, return_url):
        intent = self.intents[ref]
        if intent["status"] != "requires_confirmation":
            raise stripe_client.StripeError("Already confirmed.", definitive=True)
        assert ledger.get_item(f"CHARGE#{ref}", "CHARGE")["status"] == "pending"  # written down before any money moves
        intent["status"] = self.next
        if self.next == "succeeded":
            self.charged.append(ref)
        if self.next == "requires_action":
            intent["next_action"] = REDIRECT
        if self.error:
            raise self.error
        return dict(intent)

    def get(self, ref):
        if self.lost:
            raise stripe_client.StripeError("No answer.", definitive=False)
        return dict(self.intents[ref])

    def cancel(self, ref):
        self.intents[ref]["status"] = "canceled"
        return dict(self.intents[ref])


@pytest.fixture
def stripe(monkeypatch):
    fake = Stripe()
    monkeypatch.setattr(stripe_client, "create_customer", lambda sub, _: f"cus_{sub}")
    monkeypatch.setattr(stripe_client, "saved_cards", lambda customer: [VISA] if customer == "cus_alice" else [])
    monkeypatch.setattr(stripe_client, "saved_banks", lambda customer: [{"id": "pm_bank", "name": "Chase", "last4": "6789"}])
    monkeypatch.setattr(topup_methods, "enabled", lambda: {"us_bank_account"})
    for name, call in (("create_saved_payment", fake.create), ("confirm_saved_payment", fake.confirm),
                       ("get_payment_intent", fake.get), ("cancel_payment", fake.cancel)):
        monkeypatch.setattr(stripe_client, name, call)
    return fake


def person(as_user, who=ALICE):  # noqa: F811
    client = as_user(who)
    client.patch("/api/me", json={"country": "US"})
    ledger.update_profile(who.sub, stripeCustomer=f"cus_{who.sub}")
    return client


def tap(client, amount="25", key=KEY, method="pm_visa", currency="USD"):
    return client.post("/api/topup/saved", json={"amount": amount, "currency": currency, "methodId": method, "key": key})


def balance(client):
    return client.get("/api/me").json()["balances"]


def test_one_tap_is_charged_and_credited_once(as_user, stripe):  # noqa: F811
    alice = person(as_user)
    first, again = tap(alice).json(), tap(alice).json()
    assert (first["status"], first["balances"]) == ("paid", {"USD": "25.00"})
    assert (again["status"], again["balances"]) == ("paid", {"USD": "25.00"})
    assert stripe.charged == ["pi_1"] and main.sweep_charges()["paid"] == 0


def test_lost_answer_is_credited_by_the_sweep(as_user, stripe):  # noqa: F811
    stripe.error, stripe.lost = stripe_client.StripeError("No answer.", definitive=False), True
    alice = person(as_user)
    assert tap(alice).json()["status"] == "checking" and balance(alice) == {}
    assert main.sweep_charges()["pending"] == 1
    stripe.lost = False
    assert main.sweep_charges()["paid"] == 1 and main.sweep_charges()["paid"] == 0
    assert balance(alice) == {"USD": "25.00"} and stripe.charged == ["pi_1"]


def test_declined_card_adds_nothing(as_user, stripe):  # noqa: F811
    stripe.next, stripe.error = "requires_payment_method", stripe_client.StripeError("Your card was declined.", definitive=True)
    alice = person(as_user)
    refused = tap(alice)
    assert (refused.status_code, refused.json()["detail"]) == (402, "Your card was declined.")
    assert balance(alice) == {} and main.sweep_charges()["pending"] == 0


def test_bank_check_then_back_to_lyrpay(as_user, stripe):  # noqa: F811
    stripe.next = "requires_action"
    alice = person(as_user)
    answer = tap(alice).json()
    assert (answer["status"], answer["url"]) == ("action", "https://hooks.stripe.com/check") and balance(alice) == {}
    assert alice.post("/api/topup/confirm", json={"sessionId": "pi_1"}).status_code == 409
    stripe.intents["pi_1"]["status"] = "succeeded"
    assert as_user(BOB).post("/api/topup/confirm", json={"sessionId": "pi_1"}).status_code == 409
    alice = as_user(ALICE)
    assert alice.post("/api/topup/confirm", json={"sessionId": "pi_1"}).json()["credited"]
    assert balance(alice) == {"USD": "25.00"}


def test_unfinished_check_is_cancelled_after_an_hour(as_user, stripe):  # noqa: F811
    stripe.next = "requires_action"
    alice = person(as_user)
    tap(alice)
    assert main.sweep_charges()["pending"] == 1 and stripe.intents["pi_1"]["status"] == "requires_action"
    ledger.table().update_item(Key={"pk": "CHARGE#pi_1", "sk": "CHARGE"}, UpdateExpression="SET #a = :a", ExpressionAttributeNames={"#a": "at"},
                               ExpressionAttributeValues={":a": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()})
    assert main.sweep_charges()["failed"] == 1 and stripe.intents["pi_1"]["status"] == "canceled"
    assert balance(alice) == {}


def test_linked_bank_waits_for_the_money(as_user, stripe, monkeypatch):  # noqa: F811
    stripe.next = "processing"
    alice = person(as_user)
    assert tap(alice, method="pm_bank").json()["status"] == "pending" and balance(alice) == {}
    assert (stripe.intents["pi_1"]["kind"], stripe.intents["pi_1"]["charge"]) == ("us_bank_account", (Decimal("25.00"), "USD"))
    line = ledger.transactions("alice")[0]
    assert (line["status"], line["kind"]) == ("pending", "topup")
    tx = ledger.table().scan()["Items"]
    tx = next(i for i in tx if i["sk"].startswith("TX#"))
    assert main.check_topup(tx) == "pending"
    stripe.intents["pi_1"]["status"] = "succeeded"
    assert main.check_topup(tx) == "paid" and balance(alice) == {"USD": "25.00"}
    assert len(ledger.transactions("alice")) == 1


def test_limits_send_people_to_stripes_page(as_user, stripe):  # noqa: F811
    alice = person(as_user)
    assert tap(alice, "100.01").json() == {"status": "checkout"}
    assert tap(alice, "100", key="a" * 20).json()["status"] == "paid"
    assert tap(alice, "100", key="b" * 20).json()["status"] == "paid"
    assert tap(alice, "10", key="c" * 20).json() == {"status": "checkout"}  # $200 today already
    assert len(stripe.charged) == 2 and balance(alice) == {"USD": "200.00"}


def test_only_your_own_saved_card_can_be_charged(as_user, stripe):  # noqa: F811
    bob = person(as_user, BOB)
    assert tap(bob).status_code == 404 and stripe.intents == {}


def test_bank_linking_needs_stripe_and_the_us(as_user, stripe, monkeypatch):  # noqa: F811
    monkeypatch.setattr(stripe_client, "method_setup", lambda customer, sub, origin, kind, embedded: {"clientSecret": kind})
    alice = person(as_user)
    assert alice.post("/api/payment-cards", json={"kind": "bank", "embedded": True}).json() == {"clientSecret": "us_bank_account"}
    alice.patch("/api/me", json={"country": "BD"})
    assert alice.post("/api/payment-cards", json={"kind": "bank"}).status_code == 409
    assert alice.get("/api/payment-cards").json()["banks"] == []
    alice.patch("/api/me", json={"country": "US"})
    monkeypatch.setattr(topup_methods, "enabled", lambda: set())
    assert alice.get("/api/payment-cards").json()["canLinkBank"] is False


def test_one_tap_below_the_minimum_is_refused(as_user, stripe):
    small = tap(as_user(ALICE), amount="9.99")
    assert small.status_code == 400 and "$10.00" in small.json()["detail"]
    assert not stripe.intents
