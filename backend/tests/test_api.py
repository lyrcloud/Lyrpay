import os
from decimal import Decimal

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")
os.environ.setdefault("MAIL_SIGNING_KEY", "test-signing-key")

from app import ledger, mail, main, plaid_client, rates, stripe_client  # noqa: E402
from app.auth import User, current_user, user_from_claims  # noqa: E402
from app.money import parse_amount, quantize  # noqa: E402

ALICE = User(sub="alice", email="alice@example.com", phone="", name="Alice")
BOB = User(sub="bob", email="", phone="+14155552671", name="Bob")


@pytest.fixture
def as_user():
    def sign_in(user):
        main.app.dependency_overrides[current_user] = lambda: user
        return TestClient(main.app)
    yield sign_in
    main.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def aws(monkeypatch):
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName=ledger.TABLE_NAME,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "queue", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "pending",
                "KeySchema": [{"AttributeName": "queue", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(ledger, "_table", None)
        monkeypatch.setattr(main, "PAYOUT_CHECK_SECONDS", 0)
        monkeypatch.setattr(ledger, "CHECK_LOCK_SECONDS", 0)  # tests ask again at once; the lock has its own test
        monkeypatch.setattr(mail, "send", lambda *args, **kwargs: None)
        monkeypatch.setattr(rates, "usd_rates", lambda: {"updated": "today", "rates": {"USD": 1, "EUR": 0.9, "JPY": 150}})
        yield


def paid_session(sub, amount_total=5000, currency="usd"):
    return {"client_reference_id": sub, "payment_status": "paid", "amount_total": amount_total, "currency": currency}


def test_topup_is_credited_once(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    client = as_user(ALICE)
    first = client.post("/api/topup/confirm", json={"sessionId": "cs_test_1"}).json()
    again = client.post("/api/topup/confirm", json={"sessionId": "cs_test_1"}).json()
    assert first["credited"] and not again["credited"]
    assert again["balances"] == {"USD": "50.00"}


def test_topup_for_someone_else_is_refused(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("bob"))
    response = as_user(ALICE).post("/api/topup/confirm", json={"sessionId": "cs_test_2"})
    assert response.status_code == 409


def test_unpaid_topup_is_not_credited(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: {**paid_session("alice"), "payment_status": "unpaid"})
    assert as_user(ALICE).post("/api/topup/confirm", json={"sessionId": "cs_test_3"}).status_code == 409


def test_transfer_by_phone_and_overdraft(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    as_user(BOB).get("/api/me")
    alice = as_user(ALICE)
    alice.post("/api/topup/confirm", json={"sessionId": "cs_test_4"})

    sent = alice.post("/api/transfer", json={"to": "+1 (415) 555-2671", "amount": "20", "currency": "USD"})
    assert sent.status_code == 200 and sent.json()["balances"] == {"USD": "30.00"}

    too_much = alice.post("/api/transfer", json={"to": "+14155552671", "amount": "30.01", "currency": "USD"})
    assert too_much.status_code == 409
    assert as_user(BOB).get("/api/me").json()["balances"] == {"USD": "20.00"}


def test_unknown_recipient(as_user):
    response = as_user(ALICE).post("/api/transfer", json={"to": "nobody@example.com", "amount": "1", "currency": "USD"})
    assert response.status_code == 409


def test_convert_applies_fee_and_rounds_down(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_5"})
    result = client.post("/api/convert", json={"source": "USD", "target": "JPY", "amount": "10"}).json()
    # 10 USD * 150 * 0.995 = 1492.5 -> 1492 (JPY has no minor unit)
    assert result["receive"] == "1492"
    assert result["balances"] == {"JPY": "1492", "USD": "40.00"}


def test_amount_rules():
    assert parse_amount("12.34", "USD") == Decimal("12.34")
    with pytest.raises(ValueError):
        parse_amount("1.5", "JPY")
    with pytest.raises(ValueError):
        parse_amount("-1", "USD")
    with pytest.raises(ValueError):
        parse_amount("NaN", "USD")
    assert quantize(Decimal("1.2345"), "KWD") == Decimal("1.234")


def test_phone_login_email_is_not_a_payment_handle():
    user = user_from_claims({
        "sub": "x", "email": "14155552671@phone.lyrtrip.com", "email_verified": "false",
        "phone_number": "+14155552671", "phone_number_verified": "true",
    })
    assert user.email == "" and user.phone == "+14155552671"


def test_unverified_email_is_not_a_payment_handle():
    assert user_from_claims({"sub": "x", "email": "a@b.co", "email_verified": "false"}).email == ""
    assert user_from_claims({"sub": "x", "email": "a@b.co", "identities": "[{}]"}).email == "a@b.co"


def test_requires_sign_in():
    assert TestClient(main.app).get("/api/me").status_code == 401


@pytest.fixture
def payouts_ready(monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    monkeypatch.setattr(stripe_client, "platform", lambda: {"country": "US", "currency": "USD"})
    monkeypatch.setattr(stripe_client, "get_account", lambda _: {"payouts_enabled": True, "capabilities": {"transfers": "active"}})
    monkeypatch.setattr(stripe_client, "create_connected_account", lambda **_: {"id": "acct_1"})
    monkeypatch.setattr(stripe_client, "onboarding_link", lambda account, origin: f"https://connect.stripe.com/{account}")
    monkeypatch.setattr(stripe_client, "find_transfer", lambda account, reference: None)
    monkeypatch.setattr(stripe_client, "instant_destination", lambda account, currency: None)  # no instant bank
    monkeypatch.setattr(stripe_client, "get_transfer", lambda transfer: {"id": transfer, "reversed": False})
    monkeypatch.setattr(stripe_client, "payout_outcome", lambda transfer, payout="": "moving")  # not in the bank yet


def test_instant_withdrawal_pays_in_minutes_less_the_fee(as_user, payouts_ready, monkeypatch):
    calls = []
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: calls.append(("transfer",) + args[:3]) or {"id": "tr_9"})
    monkeypatch.setattr(stripe_client, "instant_destination", lambda account, currency: "card_1")
    monkeypatch.setattr(stripe_client, "instant_available", lambda account, currency: Decimal("100"))
    monkeypatch.setattr(stripe_client, "instant_payout", lambda account, amount, currency, destination, ref:
                        calls.append(("payout", account, amount, destination)) or {"id": "po_1"})
    monkeypatch.setattr(stripe_client, "reverse_transfer", lambda transfer, amount, currency, ref:
                        calls.append(("fee back", transfer, amount)) or {"id": "trr_1"})
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_i1"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    payouts = client.get("/api/payouts").json()
    assert (payouts["instant"], payouts["instantFeeBps"]) == (True, 100)

    # 1% of $20.01 is 20.01 cents, rounded up to 21: the whole $20.01 leaves the balance, $19.80 arrives in minutes
    result = client.post("/api/withdraw", json={"amount": "20.01", "speed": "instant"}).json()
    assert (result["instant"], result["fee"], result["balances"]) == ("sent", "0.21", {"USD": "29.99"})
    assert calls == [("transfer", "acct_1", Decimal("20.01"), "USD"), ("payout", "acct_1", Decimal("19.80"), "card_1"),
                     ("fee back", "tr_9", Decimal("0.21"))]

    # Stripe can't pay it instantly (e.g. the funds haven't cleared): standard payout, and no fee is taken back
    calls.clear()
    monkeypatch.setattr(stripe_client, "instant_available", lambda account, currency: Decimal("0"))
    result = client.post("/api/withdraw", json={"amount": "10", "speed": "instant"}).json()
    assert (result["instant"], result["fee"]) == ("standard", "0.00")
    assert calls == [("transfer", "acct_1", Decimal("10"), "USD")]
    # Too small to pay out instantly once the fee is off
    assert "Instant withdrawals are from" in client.post("/api/withdraw", json={"amount": "0.50", "speed": "instant"}).json()["detail"]


def test_instant_withdrawal_needs_an_instant_bank(as_user, payouts_ready, monkeypatch):
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: {"id": "tr_1"})
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_i2"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    assert client.get("/api/payouts").json()["instant"] is False
    assert client.post("/api/withdraw", json={"amount": "10", "speed": "instant"}).status_code == 409
    assert client.get("/api/me").json()["balances"] == {"USD": "50.00"}  # nothing left the balance


def test_instant_payout_calls_send_the_right_requests(monkeypatch):
    sent = []
    monkeypatch.setattr(stripe_client, "_request", lambda method, path, data=None, **kw: sent.append((method, path, data, kw)) or {"id": "x"})
    stripe_client.instant_payout("acct_1", Decimal("19.80"), "USD", "card_1", "tx1")
    method, path, data, kw = sent[0]
    assert (method, path, kw["account"], data["method"], data["amount"], data["destination"]) == (
        "POST", "/payouts", "acct_1", "instant", 1980, "card_1")
    monkeypatch.setattr(stripe_client, "_request", lambda method, path, data=None, **kw: {"data": [
        {"id": "ba_std", "currency": "usd", "available_payout_methods": ["standard"], "default_for_currency": True},
        {"id": "card_1", "currency": "usd", "available_payout_methods": ["standard", "instant"]},
    ]})
    assert stripe_client.instant_destination("acct_1", "USD") == "card_1"


def test_withdraw_after_onboarding(as_user, payouts_ready, monkeypatch):
    sent = []
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: sent.append(args) or {"id": "tr_1"})
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w1"})
    assert client.post("/api/payouts/onboard").status_code == 400  # needs a country
    client.patch("/api/me", json={"country": "GB"})
    assert client.post("/api/withdraw", json={"amount": "10"}).status_code == 409  # not onboarded yet

    assert client.post("/api/payouts/onboard").json()["url"].endswith("acct_1")
    assert client.get("/api/payouts").json() == {"status": "ready", "currency": "USD", "provider": "stripe", "wise": None,
                                                 "instant": False, "instantFeeBps": 100}
    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    assert result["balances"] == {"USD": "40.00"}
    # On the person's Stripe account, not in their bank yet
    assert (result["status"], result["sent"]) == ("pending", True)
    assert (result["transactions"][0]["status"], result["transactions"][0]["sent"]) == ("pending", True)
    assert sent == [("acct_1", Decimal("10"), "USD", result["transactions"][0]["id"], 0)]
    assert client.post("/api/withdraw", json={"amount": "40.01"}).status_code == 409


def test_refused_withdrawal_restores_balance(as_user, payouts_ready, monkeypatch):
    def refuse(*_):
        raise stripe_client.StripeError("Insufficient platform balance.", definitive=True)
    monkeypatch.setattr(stripe_client, "transfer_to", refuse)
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w2"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    assert client.post("/api/withdraw", json={"amount": "10"}).status_code == 502
    me = client.get("/api/me").json()
    assert me["balances"] == {"USD": "50.00"}
    assert me["transactions"][0]["status"] == "failed"


def test_withdrawal_waits_while_stripe_is_short_of_funds(as_user, payouts_ready, monkeypatch):
    tries = []

    def short(account, amount, currency, reference, attempt=0):
        tries.append(attempt)
        raise stripe_client.StripeError("Insufficient funds in Stripe account.", definitive=True, code="balance_insufficient")
    monkeypatch.setattr(stripe_client, "transfer_to", short)
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w5"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    assert result["status"] == "pending" and result["balances"] == {"USD": "40.00"}

    monkeypatch.setattr(ledger, "pending", lambda sub, kind, older_than_seconds=60: original(sub, kind, 0))
    waiting = client.get("/api/me").json()["transactions"][0]
    assert (waiting["status"], waiting["waiting"]) == ("pending", "funds")  # still short: waits again, and says why
    number = ledger.tracking_number(waiting["id"])
    assert number.startswith("LP-") and len(number) == 22
    tracked = client.get(f"/api/track/{number.lower().replace('-', ' ')}").json()["tx"]
    assert tracked["waiting"] == "funds"  # tracking asks Stripe again
    # Same shape as the statement's line, amounts as text: the wallet renders both with the same code
    assert tracked == client.get("/api/me").json()["transactions"][0]
    assert tracked["amount"] == "-10" and "attempt" not in tracked and "reference" not in tracked
    assert as_user(CAROL).get(f"/api/track/{number}").status_code == 404  # only its owner can track it
    client = as_user(ALICE)
    assert client.get("/api/track/LP-0000-0000-0000-0000").status_code == 404

    # Once Stripe's funds clear, the next try (with a fresh key) sends it, and it no longer waits
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: tries.append(args[4]) or {"id": "tr_later"})
    response = client.get(f"/api/track/{number}")
    assert response.status_code == 200, response.text
    tracked = response.json()["tx"]
    assert (tracked["status"], tracked["sent"]) == ("pending", True) and "waiting" not in tracked
    assert client.get("/api/me").json()["balances"] == {"USD": "40.00"}
    assert tries == [0, 1, 2, 3, 4]


def test_unanswered_withdrawal_is_settled_later(as_user, payouts_ready, monkeypatch):
    def no_answer(*_):
        raise stripe_client.StripeError("Stripe didn't answer in time.", definitive=False)
    monkeypatch.setattr(stripe_client, "transfer_to", no_answer)
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w3"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    assert result["status"] == "pending" and result["balances"] == {"USD": "40.00"}
    tx_id = result["transactions"][0]["id"]

    # Too recent to touch: a request may still be working on it
    assert client.get("/api/me").json()["transactions"][0]["status"] == "pending"

    # Stripe did make the transfer: it's found and recorded, never sent twice
    sent = []
    monkeypatch.setattr(ledger, "pending", lambda sub, kind, older_than_seconds=60: original(sub, kind, 0))
    monkeypatch.setattr(stripe_client, "find_transfer", lambda account, reference: {"id": "tr_found"} if reference == tx_id else None)
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: sent.append(args) or {"id": "tr_new"})
    me = client.get("/api/me").json()
    assert me["transactions"][0]["status"] == "pending" and me["transactions"][0]["sent"] is True
    assert sent == [] and me["balances"] == {"USD": "40.00"}


def test_unanswered_withdrawal_is_retried_when_stripe_has_none(as_user, payouts_ready, monkeypatch):
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *_: (_ for _ in ()).throw(stripe_client.StripeError("timeout", definitive=False)))
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w4"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    client.post("/api/withdraw", json={"amount": "10"})

    monkeypatch.setattr(ledger, "pending", lambda sub, kind, older_than_seconds=60: original(sub, kind, 0))
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *_: {"id": "tr_retry"})
    assert client.get("/api/me").json()["transactions"][0]["sent"] is True



def test_sweep_settles_withdrawals_for_people_who_never_return(as_user, payouts_ready, monkeypatch):
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *_: (_ for _ in ()).throw(stripe_client.StripeError("timeout", definitive=False)))
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w5"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    client.post("/api/withdraw", json={"amount": "10"})
    assert main.sweep_withdrawals() == {"paid": 0, "failed": 0, "pending": 0, "errors": 0}  # too recent

    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    assert main.sweep_withdrawals()["pending"] == 1  # Stripe still not answering: left alone
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *_: {"id": "tr_sweep"})
    assert main.sweep_withdrawals()["pending"] == 1  # sent, not in the bank yet
    monkeypatch.setattr(stripe_client, "payout_outcome", lambda transfer, payout="": "paid")
    assert main.sweep_withdrawals()["paid"] == 1
    assert main.sweep_withdrawals()["paid"] == 0  # settled ones leave the index
    tx = ledger.transactions("alice")[0]
    assert tx["status"] == "paid" and "queue" not in tx



@pytest.fixture
def sent_withdrawal(as_user, payouts_ready, monkeypatch):
    """Alice's $10 of $50, already transferred to her Stripe account (tr_sent). Any second transfer fails the test."""
    made = []
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *args: made.append(args) or {"id": "tr_sent"})
    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_po"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    client.post("/api/withdraw", json={"amount": "10"})
    yield client
    assert len(made) == 1


def test_withdrawal_is_paid_only_once_the_bank_has_it(sent_withdrawal, monkeypatch):
    assert main.sweep_withdrawals()["pending"] == 1
    line = sent_withdrawal.get("/api/me").json()["transactions"][0]
    assert (line["status"], line["sent"]) == ("pending", True)
    monkeypatch.setattr(stripe_client, "payout_outcome", lambda transfer, payout="": "paid")
    assert main.sweep_withdrawals()["paid"] == 1
    me = sent_withdrawal.get("/api/me").json()
    assert me["transactions"][0]["status"] == "paid" and me["balances"] == {"USD": "40.00"}


def test_refused_payout_returns_to_the_balance_only_once_taken_back(sent_withdrawal, monkeypatch):
    monkeypatch.setattr(stripe_client, "payout_outcome", lambda transfer, payout="": "failed")

    def refuse(*_):
        raise stripe_client.StripeError("Insufficient funds on the connected account.", definitive=True)
    monkeypatch.setattr(stripe_client, "take_back_transfer", refuse)
    assert main.sweep_withdrawals()["pending"] == 1
    me = sent_withdrawal.get("/api/me").json()
    assert me["balances"] == {"USD": "40.00"}  # Lyrpay hasn't got it back, so it isn't credited
    assert (me["transactions"][0]["status"], me["transactions"][0]["waiting"]) == ("pending", "bank")

    back = []
    monkeypatch.setattr(stripe_client, "take_back_transfer", lambda *args: back.append(args) or {"id": "trr_1"})
    assert main.sweep_withdrawals()["failed"] == 1
    assert main.sweep_withdrawals()["failed"] == 0
    me = sent_withdrawal.get("/api/me").json()
    assert me["balances"] == {"USD": "50.00"} and me["transactions"][0]["status"] == "failed"
    assert [b[0] for b in back] == ["tr_sent"]


def test_transfer_already_taken_back_is_credited_without_a_second_reversal(sent_withdrawal, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_transfer", lambda transfer: {"id": transfer, "reversed": True})
    monkeypatch.setattr(stripe_client, "take_back_transfer", lambda *_: pytest.fail("taken back twice"))
    assert main.sweep_withdrawals()["failed"] == 1
    assert sent_withdrawal.get("/api/me").json()["balances"] == {"USD": "50.00"}


def test_unanswered_payout_check_leaves_the_withdrawal_alone(sent_withdrawal, monkeypatch):
    def no_answer(*_):
        raise stripe_client.StripeError("Stripe didn't answer in time.", definitive=False)
    monkeypatch.setattr(stripe_client, "payout_outcome", no_answer)
    assert main.sweep_withdrawals()["pending"] == 1
    monkeypatch.setattr(main, "PAYOUT_CHECK_SECONDS", 600)
    monkeypatch.setattr(stripe_client, "get_transfer", lambda _: pytest.fail("asked again too soon"))
    assert main.sweep_withdrawals()["pending"] == 1


@pytest.mark.parametrize("payouts, inside, balance, instant, expected", [
    ([], {}, 1000, "", "moving"),                                                      # still on the Stripe account
    ([("po_1", "in_transit", True)], {"po_1": "py_1"}, 0, "", "moving"),
    ([("po_1", "paid", True)], {"po_1": "py_1"}, 700, "", "paid"),
    ([("po_1", "paid", True)], {"po_1": "py_other"}, 1000, "", "moving"),              # someone else's money moved
    ([("po_1", "failed", True)], {"po_1": "py_1"}, 1000, "", "failed"),
    ([("po_2", "paid", True), ("po_1", "failed", True)], {"po_1": "py_1"}, 0, "", "paid"),  # sent again, and arrived
    ([("po_2", "paid", False)], {}, 0, "", "paid"),                                    # paid out by hand
    ([("po_2", "paid", False)], {}, 1000, "", "moving"),
    ([("po_1", "canceled", True)], {"po_1": "py_1"}, 1000, "", "moving"),
    ([], {}, 0, "paid", "paid"),
    ([], {}, 0, "failed", "failed"),
    ([], {}, 0, "pending", "moving"),
])
def test_payout_outcome(monkeypatch, payouts, inside, balance, instant, expected):
    def request(method, path, data=None, params=None, account=None, **_):
        assert (method, account) == ("GET", "acct_1")
        if path == "/payouts/po_instant":
            return {"status": instant}
        if path == "/payouts":
            assert params["created[gte]"] == 100
            return {"data": [{"id": i, "status": s, "automatic": a} for i, s, a in payouts]}
        if path == "/balance_transactions":
            return {"data": [{"source": inside.get(params["payout"])}]}
        assert path == "/balance"
        return {"available": [{"amount": balance, "currency": "usd"}], "pending": []}
    monkeypatch.setattr(stripe_client, "_request", request)
    transfer = {"destination": "acct_1", "destination_payment": "py_1", "created": 100}
    assert stripe_client.payout_outcome(transfer, "po_instant" if instant else "") == expected


def bank_session(sub, intent="pi_bank"):
    return {**paid_session(sub), "status": "complete", "payment_status": "unpaid", "payment_intent": intent}


def test_bank_topup_waits_then_is_credited_once(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: bank_session("alice"))
    monkeypatch.setattr(stripe_client, "get_payment_intent", lambda _: {"status": "processing"})
    client = as_user(ALICE)
    first = client.post("/api/topup/confirm", json={"sessionId": "cs_bank_1"}).json()
    client.post("/api/topup/confirm", json={"sessionId": "cs_bank_1"})  # back on the page again: still one line
    assert first["pending"] and not first["credited"] and first["balances"] == {}
    assert [(t["kind"], t["status"]) for t in first["transactions"]] == [("topup", "pending")]

    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    assert main.sweep_topups()["pending"] == 1  # still on its way
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    assert main.sweep_topups()["paid"] == 1
    assert main.sweep_topups()["paid"] == 0  # settled ones leave the index
    again = client.post("/api/topup/confirm", json={"sessionId": "cs_bank_1"}).json()
    assert not again["credited"] and again["balances"] == {"USD": "50.00"}
    assert [(t["kind"], t["status"]) for t in again["transactions"]] == [("topup", "paid")]


def test_refused_bank_topup_is_marked_failed(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: bank_session("alice"))
    monkeypatch.setattr(stripe_client, "get_payment_intent", lambda _: {"status": "requires_payment_method"})
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_bank_2"})
    monkeypatch.setattr(ledger, "pending", lambda sub, kind, older_than_seconds=60: original(sub, kind, 0))
    me = client.get("/api/me").json()
    assert me["balances"] == {} and me["transactions"][0]["status"] == "failed"
    assert "queue" not in ledger.transactions("alice")[0]


def test_bank_topup_waits_when_stripe_wont_say(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: bank_session("alice"))
    def refused(_):
        raise stripe_client.StripeError("The provided key does not have the required permissions", definitive=True)
    monkeypatch.setattr(stripe_client, "get_payment_intent", refused)
    as_user(ALICE).post("/api/topup/confirm", json={"sessionId": "cs_bank_3"})
    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    assert main.sweep_topups()["pending"] == 1


original = ledger.pending
original_all = ledger.all_pending


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mail, "send", lambda to, subject, text, html, unsubscribe="": sent.append((to, subject, text)))
    monkeypatch.setattr(mail, "SEND_INTERVAL_SECONDS", 0)
    return sent


def test_welcome_email_goes_out_once(as_user, outbox):
    alice = as_user(ALICE)
    alice.get("/api/me")
    alice.get("/api/me")
    as_user(BOB).get("/api/me")  # mobile-number account with no email
    assert [(to, subject) for to, subject, _ in outbox] == [("alice@example.com", "Welcome to Lyrpay!")]
    assert "Welcome to Lyrpay, Alice!" in outbox[0][2]


def test_update_reaches_everyone_once_and_respects_unsubscribe(as_user, outbox):
    carol = User(sub="carol", email="carol@example.com", phone="", name="Carol King")
    for user in (ALICE, BOB, carol):
        as_user(user).get("/api/me")
    outbox.clear()

    preview = mail.send_update("lyrpay-live-2026-10")
    assert preview["dryRun"] and preview["emails"] == ["alice@example.com", "carol@example.com"] and not outbox

    token = mail.unsubscribe_token("carol@example.com")
    page = as_user(ALICE).get(f"/api/unsubscribe?t={token}")
    assert page.status_code == 200 and "unsubscribed" in page.text
    assert as_user(ALICE).post("/api/unsubscribe?t=forged.token").status_code == 400

    first = mail.send_update("lyrpay-live-2026-10", dry_run=False)
    again = mail.send_update("lyrpay-live-2026-10", dry_run=False)
    assert (first["sent"], again["sent"], again["skipped"]) == (1, 0, 1)
    assert [(to, subject) for to, subject, _ in outbox] == [("alice@example.com", "Lyrpay is live at lyrpay.com")]
    assert "Lyrpay is live, Alice" in outbox[0][2] and "/api/unsubscribe?t=" in outbox[0][2]


def test_failed_update_send_can_be_retried(as_user, monkeypatch):
    as_user(ALICE).get("/api/me")
    def refuse(*args, **kwargs):
        raise RuntimeError("SES is down")
    monkeypatch.setattr(mail, "send", refuse)
    monkeypatch.setattr(mail, "SEND_INTERVAL_SECONDS", 0)
    assert mail.send_update("lyrpay-live-2026-10", dry_run=False)["failed"] == 1
    monkeypatch.setattr(mail, "send", lambda *args, **kwargs: None)
    assert mail.send_update("lyrpay-live-2026-10", dry_run=False)["sent"] == 1


ADMIN = User(sub="admin", email="lyrclouds@gmail.com", phone="", name="Lyr Admin")


def test_only_the_super_admin_sees_the_overview(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    as_user(BOB).get("/api/me")
    alice = as_user(ALICE)
    assert alice.get("/api/me").json()["admin"] is False
    alice.post("/api/topup/confirm", json={"sessionId": "cs_test_admin"})
    alice.post("/api/transfer", json={"to": "+14155552671", "amount": "10", "currency": "USD"})
    assert alice.get("/api/admin/overview").status_code == 403

    admin = as_user(ADMIN)
    assert admin.get("/api/me").json()["admin"] is True
    overview = admin.get("/api/admin/overview").json()
    assert overview["totals"]["users"] == 3
    assert overview["totals"]["heldUsd"] == 50.0
    # 50 added + 10 sent; the matching receive isn't counted twice
    assert overview["totals"]["volumeUsd"] == 60.0
    assert overview["byKind"]["receive"]["count"] == 1
    assert {u["email"] for u in overview["users"]} >= {"alice@example.com", "lyrclouds@gmail.com"}
    assert overview["recent"][0]["kind"] in ("send", "receive")


def test_unverified_admin_email_is_not_admin(as_user):
    # Without a verified email the claims give no email, so the address can't be borrowed
    claims = {"sub": "x", "email": "lyrclouds@gmail.com", "email_verified": "false"}
    assert as_user(user_from_claims(claims)).get("/api/admin/overview").status_code == 403


CAROL = User(sub="carol", email="carol@example.com", phone="", name="Carol King")


def top_up(client, monkeypatch, sub, session_id, amount_total=5000, currency="usd", coupon=""):
    session = {**paid_session(sub, amount_total, currency), "metadata": {"coupon": coupon} if coupon else {}}
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: session)
    return client.post("/api/topup/confirm", json={"sessionId": session_id}).json()


def test_gift_card_is_redeemed_once_by_anyone(as_user, monkeypatch, outbox):
    alice = as_user(ALICE)
    top_up(alice, monkeypatch, "alice", "cs_gift_1")
    bought = alice.post("/api/giftcards", json={"amount": "20", "currency": "USD", "toEmail": "carol@example.com", "toName": "Carol", "message": "Happy birthday"}).json()
    code = bought["card"]["code"]
    assert bought["balances"] == {"USD": "30.00"} and bought["emailed"]
    assert any(to == "carol@example.com" and code in text for to, _, text in outbox)

    bob = as_user(BOB)
    redeemed = bob.post("/api/giftcards/redeem", json={"code": code.lower().replace("-", "")}).json()
    assert redeemed["balances"] == {"USD": "20.00"} and redeemed["from"] == "Alice"
    assert bob.post("/api/giftcards/redeem", json={"code": code}).status_code == 409
    assert as_user(ALICE).post("/api/giftcards/cancel", json={"code": code}).status_code == 409
    # The buyer sees it as used, without the full code
    card = as_user(ALICE).get("/api/rewards").json()["giftCards"][0]
    assert card["status"] == "redeemed" and card["code"] != code


def test_unused_gift_card_can_be_cancelled_only_by_its_buyer(as_user, monkeypatch):
    alice = as_user(ALICE)
    top_up(alice, monkeypatch, "alice", "cs_gift_2")
    code = alice.post("/api/giftcards", json={"amount": "10", "currency": "USD"}).json()["card"]["code"]
    assert as_user(BOB).post("/api/giftcards/cancel", json={"code": code}).status_code == 409
    assert as_user(ALICE).post("/api/giftcards/cancel", json={"code": code}).json()["balances"] == {"USD": "50.00"}
    assert as_user(ALICE).post("/api/giftcards", json={"amount": "60", "currency": "USD"}).status_code == 409


def test_promo_code_bonus_respects_its_limits(as_user, monkeypatch):
    coupon = {"code": "launch10", "kind": "percent", "value": "10", "maxBonusUsd": "3", "maxUses": 2}
    assert as_user(ALICE).post("/api/admin/coupons", json=coupon).status_code == 403
    admin = as_user(ADMIN)
    assert admin.post("/api/admin/coupons", json=coupon).json()["coupon"]["code"] == "LAUNCH10"
    assert admin.post("/api/admin/coupons", json=coupon).status_code == 409

    alice = as_user(ALICE)
    assert alice.get("/api/coupons/check", params={"code": "launch10", "amount": "10", "currency": "USD"}).json()["bonus"] == "1.00"
    first = top_up(alice, monkeypatch, "alice", "cs_coupon_1", coupon="LAUNCH10")
    # 10% of $50 is $5, capped at $3
    assert first["bonus"] == "3.00" and first["balances"] == {"USD": "53.00"}
    again = top_up(alice, monkeypatch, "alice", "cs_coupon_2", coupon="LAUNCH10")
    assert again["bonus"] == "0.00" and "already used" in again["couponNote"]
    # Confirming the same payment twice never adds the bonus twice
    assert top_up(alice, monkeypatch, "alice", "cs_coupon_1", coupon="LAUNCH10")["balances"] == {"USD": "103.00"}

    bob = as_user(BOB)
    assert top_up(bob, monkeypatch, "bob", "cs_coupon_3", coupon="LAUNCH10")["bonus"] == "3.00"
    carol = as_user(CAROL)
    assert "fully used" in top_up(carol, monkeypatch, "carol", "cs_coupon_4", coupon="LAUNCH10")["couponNote"]

    as_user(ADMIN).patch("/api/admin/coupons/LAUNCH10", json={"active": False})
    assert as_user(CAROL).get("/api/coupons/check", params={"code": "LAUNCH10", "amount": "10", "currency": "USD"}).status_code == 400


def test_referral_pays_once_after_the_first_qualifying_top_up(as_user, monkeypatch):
    alice = as_user(ALICE)
    code = alice.get("/api/rewards").json()["referral"]["code"]
    assert alice.post("/api/referral/claim", json={"code": code}).status_code == 400

    carol = as_user(CAROL)
    assert carol.post("/api/referral/claim", json={"code": code}).json()["referrer"] == "Alice"
    assert carol.post("/api/referral/claim", json={"code": code}).status_code == 409
    # Below the $20 minimum: no bonus yet
    top_up(carol, monkeypatch, "carol", "cs_ref_1", amount_total=1000)
    assert as_user(ALICE).get("/api/me").json()["balances"] == {}
    # as_user switches who every client acts as, so sign Carol in again
    top_up(as_user(CAROL), monkeypatch, "carol", "cs_ref_2", amount_total=2500)
    top_up(as_user(CAROL), monkeypatch, "carol", "cs_ref_3", amount_total=2500)
    assert as_user(ALICE).get("/api/me").json()["balances"] == {"USD": "5.00"}
    summary = as_user(ALICE).get("/api/rewards").json()["referral"]
    assert (summary["signups"], summary["rewarded"]) == (1, 1)


def test_business_account_gets_lower_fee_and_bulk_payments(as_user, monkeypatch, outbox):
    as_user(BOB).get("/api/me")
    as_user(CAROL).get("/api/me")
    alice = as_user(ALICE)
    top_up(alice, monkeypatch, "alice", "cs_biz_1", amount_total=10000)
    application = {"company": "Alice Imports Ltd", "country": "GB", "registrationId": "GB123456", "monthlyVolume": "10k-100k"}
    assert alice.post("/api/business/apply", json={**application, "registrationId": "?"}).status_code == 400
    assert alice.post("/api/business/apply", json=application).json()["business"]["status"] == "pending"
    payroll = {"currency": "USD", "payments": [{"to": "+14155552671", "amount": "10"}, {"to": "carol@example.com", "amount": "15", "note": "Invoice 7"}]}
    assert alice.post("/api/business/pay", json=payroll).status_code == 403

    admin = as_user(ADMIN)
    assert admin.get("/api/admin/businesses").json()["businesses"][0]["company"] == "Alice Imports Ltd"
    assert admin.post("/api/admin/businesses/alice/review", json={"status": "approved"}).json()["business"]["status"] == "approved"
    assert any(to == "alice@example.com" and "approved" in subject for to, subject, _ in outbox)

    alice = as_user(ALICE)
    assert alice.get("/api/business").json()["feeBps"] == 25
    # A bad line stops the whole batch
    bad = {"currency": "USD", "payments": [*payroll["payments"], {"to": "nobody@example.com", "amount": "1"}]}
    response = alice.post("/api/business/pay", json=bad)
    assert response.status_code == 400 and "Line 3" in response.json()["detail"]
    paid = alice.post("/api/business/pay", json=payroll).json()
    assert (paid["paid"], paid["total"], paid["balances"]) == (2, "25.00", {"USD": "75.00"})
    received = as_user(CAROL).get("/api/me").json()["transactions"][0]
    assert received["counterparty"] == "Alice Imports Ltd" and received["note"] == "Invoice 7"
    too_much = {"currency": "USD", "payments": [{"to": "carol@example.com", "amount": "100"}]}
    assert as_user(ALICE).post("/api/business/pay", json=too_much).status_code == 409
    assert as_user(CAROL).get("/api/me").json()["balances"] == {"USD": "15.00"}


def test_admin_can_change_referral_and_business_settings(as_user):
    assert as_user(ALICE).put("/api/admin/settings", json={"referrerBonusUsd": "50"}).status_code == 403
    admin = as_user(ADMIN)
    assert admin.put("/api/admin/settings", json={"businessFeeBps": "500"}).status_code == 400
    saved = admin.put("/api/admin/settings", json={"referrerBonusUsd": "7.5", "businessFeeBps": "10"}).json()["settings"]
    assert saved["referrerBonusUsd"] == "7.50" and saved["businessFeeBps"] == 10


# ── Cards ────────────────────────────────────────────────────────────────────

import hashlib  # noqa: E402
import hmac  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

from app import cards  # noqa: E402

WHSEC = "whsec_test"


@pytest.fixture
def issuing(monkeypatch, as_user):
    """Issuing switched on, with Alice holding card ic_1 and $50 on her balance."""
    monkeypatch.setattr(cards, "_status", (time.time(), True))
    monkeypatch.setattr(cards, "_webhook_secret", WHSEC)
    monkeypatch.setattr(stripe_client, "platform", lambda: {"country": "US", "currency": "USD"})
    monkeypatch.setattr(stripe_client, "create_cardholder", lambda **kw: {"id": "ich_1"})
    monkeypatch.setattr(stripe_client, "create_card", lambda **kw: {"id": "ic_1", "last4": "4242", "brand": "Visa", "exp_month": 10, "exp_year": 2029, "currency": "usd", "status": "active"})
    alice = as_user(ALICE)
    alice.get("/api/me")
    alice.patch("/api/me", json={"country": "US"})
    top_up(alice, monkeypatch, "alice", "cs_card", amount_total=5000)
    application = {"firstName": "Alice", "lastName": "Smith", "dob": "1990-04-01", "line1": "1 Main St", "city": "Austin",
                   "state": "TX", "postalCode": "78701", "acceptTerms": True}
    assert alice.post("/api/cards", json=application).json()["card"]["last4"] == "4242"
    return alice


def send_event(client, kind, obj, secret=WHSEC):
    payload = json.dumps({"type": kind, "api_version": "2024-06-20", "data": {"object": obj}}).encode()
    stamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return client.post("/api/stripe/issuing", content=payload, headers={"stripe-signature": f"t={stamp},v1={signature}"})


CARD = {"id": "ic_1", "last4": "4242", "metadata": {"user": "alice"}}


def auth(auth_id, cents, status="pending"):
    return {"id": auth_id, "card": CARD, "currency": "usd", "amount": cents, "status": status, "approved": True,
            "pending_request": {"amount": cents, "currency": "usd"}, "merchant_data": {"name": "Coffee Co"}}


def balance(client):
    return client.get("/api/me").json()["balances"].get("USD")


def test_card_payment_is_held_captured_and_tipped(issuing):
    assert send_event(issuing, "issuing_authorization.request", auth("iauth_1", 2000)).json() == {"approved": True}
    assert balance(issuing) == "30.00"
    # Asked again (Stripe retries): same answer, held once
    assert send_event(issuing, "issuing_authorization.request", auth("iauth_1", 2000)).json() == {"approved": True}
    assert balance(issuing) == "30.00"
    # Captured with a tip, then closed
    txn = {"id": "ipi_1", "type": "capture", "amount": -2300, "currency": "usd", "authorization": "iauth_1", "card": "ic_1"}
    send_event(issuing, "issuing_transaction.created", txn)
    send_event(issuing, "issuing_transaction.created", txn)
    send_event(issuing, "issuing_authorization.updated", auth("iauth_1", 0, status="closed"))
    assert balance(issuing) == "27.00"
    line = issuing.get("/api/me").json()["transactions"][0]
    assert (line["kind"], line["amount"], line["status"], line["counterparty"]) == ("card", "-23.00", "paid", "Coffee Co")


def test_card_payment_over_the_balance_is_declined(issuing):
    assert send_event(issuing, "issuing_authorization.request", auth("iauth_2", 6000)).json() == {"approved": False}
    assert balance(issuing) == "50.00"


def test_reversed_hold_and_late_capture_in_any_order(issuing):
    send_event(issuing, "issuing_authorization.request", auth("iauth_3", 1500))
    send_event(issuing, "issuing_authorization.updated", auth("iauth_3", 0, status="reversed"))
    assert balance(issuing) == "50.00"
    assert issuing.get("/api/me").json()["transactions"][0]["status"] == "failed"
    # A capture that arrives after the close still charges what the merchant took
    send_event(issuing, "issuing_transaction.created", {"id": "ipi_3", "type": "capture", "amount": -1000, "currency": "usd", "authorization": "iauth_3", "card": "ic_1"})
    assert balance(issuing) == "40.00"


def test_refund_and_timeout_approval(issuing):
    send_event(issuing, "issuing_transaction.created", {"id": "ipi_r", "type": "refund", "amount": 500, "currency": "usd",
                                                         "card": {"id": "ic_1", "metadata": {"user": "alice"}}, "merchant_data": {"name": "Shop"}})
    assert balance(issuing) == "55.00"
    # Stripe approved without asking (timeout): held anyway, even past the balance
    send_event(issuing, "issuing_authorization.created", auth("iauth_t", 6000))
    assert balance(issuing) == "-5.00"


def test_card_webhook_needs_a_valid_signature(issuing):
    assert send_event(issuing, "issuing_authorization.request", auth("iauth_x", 100), secret="whsec_wrong").status_code == 400
    assert balance(issuing) == "50.00"


def test_cards_only_for_their_owner_and_once(issuing, as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "card_ephemeral_key", lambda card_id, nonce: {"secret": "ek_test"})
    monkeypatch.setattr(stripe_client, "set_card_status", lambda card_id, status: {"status": status})
    assert issuing.post("/api/cards/ic_1/reveal", json={"nonce": "n"}).json()["secret"] == "ek_test"
    assert issuing.post("/api/cards/ic_1/freeze", json={"frozen": True}).json()["card"]["status"] == "inactive"
    application = {"firstName": "Alice", "lastName": "Smith", "dob": "1990-04-01", "line1": "1 Main St", "city": "Austin", "postalCode": "78701", "acceptTerms": True}
    assert issuing.post("/api/cards", json=application).status_code == 400
    bob = as_user(BOB)
    assert bob.post("/api/cards/ic_1/reveal", json={"nonce": "n"}).status_code == 400
    assert bob.post("/api/cards/ic_1/freeze", json={"frozen": True}).status_code == 400


LITHIC_SECRET = b"lithic-test-secret"


@pytest.fixture
def lithic(monkeypatch, as_user):
    """Lithic's sandbox as the card provider, Alice an admin with $50, holding card lc_1."""
    from app import lithic_client
    monkeypatch.setattr(lithic_client, "keys", lambda: {"api_key": "test-key-123", "env": "sandbox"})
    monkeypatch.setattr(lithic_client, "asa_secret", lambda: LITHIC_SECRET)
    monkeypatch.setattr(lithic_client, "events_secret", lambda url: LITHIC_SECRET)
    monkeypatch.setattr(lithic_client, "create_card", lambda sub, name: {
        "token": "lc_1", "last_four": "9516", "exp_month": "12", "exp_year": "2031", "state": "OPEN", "cardholder_currency": "USD"})
    monkeypatch.setattr(main, "ADMIN_EMAILS", {ALICE.email})
    alice = as_user(ALICE)
    alice.get("/api/me")
    alice.patch("/api/me", json={"country": "US"})
    top_up(alice, monkeypatch, "alice", "cs_lithic", amount_total=5000)
    application = {"firstName": "Alice", "lastName": "Smith", "dob": "1990-04-01", "line1": "1 Main St", "city": "Austin",
                   "state": "TX", "postalCode": "78701", "acceptTerms": True}
    card = alice.post("/api/cards", json=application).json()["card"]
    assert (card["last4"], card["status"], card["provider"]) == ("9516", "active", "lithic")
    return alice


def lithic_send(client, path, body, secret=LITHIC_SECRET):
    import base64
    payload = json.dumps(body).encode()
    event_id, stamp = "msg_1", str(int(time.time()))
    signature = base64.b64encode(hmac.new(secret, f"{event_id}.{stamp}.".encode() + payload, hashlib.sha256).digest()).decode()
    return client.post(path, content=payload, headers={"webhook-id": event_id, "webhook-timestamp": stamp,
                                                       "webhook-signature": f"v1,{signature}"})


def asa(token, cents, card="lc_1", status="AUTHORIZATION"):
    return {"token": token, "status": status, "card": {"token": card, "last_four": "9516"},
            "amounts": {"cardholder": {"amount": cents, "currency": "USD"}}, "merchant": {"descriptor": "COFFEE CO"}}


def lithic_txn(token, status, events):
    return {"event_type": "card_transaction.updated", "payload": {
        "token": token, "card_token": "lc_1", "status": status, "merchant": {"descriptor": "COFFEE CO"},
        "events": [{"token": f"{token}-{i}", "type": kind, "result": "APPROVED", "effective_polarity": polarity,
                    "amounts": {"cardholder": {"amount": cents, "currency": "USD"}}}
                   for i, (kind, cents, polarity) in enumerate(events)]}}


def test_lithic_card_payment_is_approved_from_the_balance_then_settled(lithic):
    assert lithic_send(lithic, "/api/lithic/asa", asa("t1", 2000)).json() == {"result": "APPROVED"}
    assert balance(lithic) == "30.00"
    assert lithic_send(lithic, "/api/lithic/asa", asa("t1", 2000)).json() == {"result": "APPROVED"}  # retried: held once
    assert balance(lithic) == "30.00"
    # Over what's left: declined, nothing held
    assert lithic_send(lithic, "/api/lithic/asa", asa("t2", 3001)).json() == {"result": "INSUFFICIENT_FUNDS"}
    assert balance(lithic) == "30.00"
    # The merchant takes $18 of the $20 held; once settled, the other $2 comes back. Sent twice: applied once
    settled = lithic_txn("t1", "SETTLED", [("AUTHORIZATION", 2000, "DEBIT"), ("CLEARING", 1800, "DEBIT")])
    assert lithic_send(lithic, "/api/lithic/events", settled).status_code == 200
    lithic_send(lithic, "/api/lithic/events", settled)
    assert balance(lithic) == "32.00"
    line = next(t for t in lithic.get("/api/me").json()["transactions"] if t.get("reference") == "t1" or t["kind"] == "card")
    assert line["status"] == "paid"
    # A refund later credits the balance, once
    refund = lithic_txn("t3", "SETTLED", [("RETURN", 500, "CREDIT")])
    lithic_send(lithic, "/api/lithic/events", refund)
    lithic_send(lithic, "/api/lithic/events", refund)
    assert balance(lithic) == "37.00"
    # A voided authorization gives the whole hold back
    lithic_send(lithic, "/api/lithic/asa", asa("t4", 1000))
    assert balance(lithic) == "27.00"
    lithic_send(lithic, "/api/lithic/events", lithic_txn("t4", "VOIDED", [("AUTHORIZATION", 1000, "DEBIT"), ("AUTHORIZATION_REVERSAL", 1000, "CREDIT")]))
    assert balance(lithic) == "37.00"


def test_lithic_requests_need_a_valid_signature_and_a_lyrpay_card(lithic):
    assert lithic_send(lithic, "/api/lithic/asa", asa("t9", 100), secret=b"wrong").status_code == 400
    assert lithic_send(lithic, "/api/lithic/asa", asa("t9", 100, card="someone-else")).json() == {"result": "SUSPECTED_FRAUD"}
    assert balance(lithic) == "50.00"


def test_lithic_sandbox_cards_are_for_admins_only(lithic, as_user, monkeypatch):
    from app import lithic_client
    monkeypatch.setattr(lithic_client, "set_state", lambda token, state: {"state": state})
    monkeypatch.setattr(lithic_client, "embed_session", lambda token, origin: "sess_1")
    assert lithic.post("/api/cards/lc_1/freeze", json={"frozen": True}).json()["card"]["status"] == "inactive"
    assert lithic.post("/api/cards/lc_1/embed").json() == {"session": "sess_1"}
    info = lithic.get("/api/cards").json()
    assert (info["live"], info["provider"], info["lithicEnv"], info["test"]) == (True, "lithic", "SANDBOX", True)
    # Not an admin: no sandbox card, and the waitlist isn't told cards are live
    bob = as_user(BOB)
    assert bob.get("/api/cards").json()["live"] is False
    assert bob.post("/api/cards/lc_1/embed").status_code == 400
    assert cards.issuing_live() is False


def test_cards_wait_for_issuing(as_user, monkeypatch):
    monkeypatch.setattr(cards, "_status", (time.time(), False))
    alice = as_user(ALICE)
    status = alice.get("/api/cards").json()
    assert status["live"] is False and status["cards"] == []
    assert alice.post("/api/cards", json={}).status_code == 409
    assert alice.post("/api/cards/waitlist").json()["waitlisted"] is True
    assert alice.get("/api/cards").json()["waitlisted"] is True


def test_crypto_markets_fall_back_to_converted_usd(monkeypatch):
    import httpx

    def fake_get(url, params):
        if params["vs_currency"] != "usd":
            return httpx.Response(400, request=httpx.Request("GET", url))
        return httpx.Response(200, request=httpx.Request("GET", url), json=[{
            "id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "image": "", "current_price": 100,
            "price_change_percentage_24h": 1.5, "market_cap": 1000, "sparkline_in_7d": {"price": [100] * 12},
        }])

    monkeypatch.setattr(rates._http, "get", fake_get)
    monkeypatch.setattr(rates, "_cache", {})
    coin = TestClient(main.app).get("/api/crypto/markets?vs=jpy").json()["coins"][0]
    assert coin["price"] == 15000 and coin["marketCap"] == 150000 and coin["sparkline"] == [15000, 15000]


def test_topup_below_the_minimum_is_refused(as_user, monkeypatch):
    monkeypatch.setattr(stripe_client, "create_checkout", lambda **_: {"id": "cs_test_min", "url": "https://checkout.stripe.com/x"})
    client = as_user(ALICE)
    assert client.get("/api/config").json()["topupLeastUsd"] == "10"
    small = client.post("/api/topup", json={"amount": "9.99", "currency": "USD"})
    assert small.status_code == 400 and "$10.00" in small.json()["detail"]
    # The same worth in another currency: 150 yen to the dollar here
    assert client.post("/api/topup", json={"amount": "1499", "currency": "JPY"}).status_code == 400
    assert client.post("/api/topup", json={"amount": "1500", "currency": "JPY"}).status_code == 200
    # The session id lets the mobile app confirm the payment itself
    assert client.post("/api/topup", json={"amount": "10", "currency": "USD"}).json() == {
        "url": "https://checkout.stripe.com/x", "sessionId": "cs_test_min",
    }


ADMIN = User(sub="admin", email="lyrclouds@gmail.com", phone="", name="Ada Admin")


@pytest.fixture
def plaid(monkeypatch):
    """Plaid with sandbox keys switched on for a deliberate admin test, a person who finished the Hosted Link page,
    and a payout Plaid has taken."""
    monkeypatch.setattr(plaid_client, "_keys", {"client_id": "c", "secret": "s", "env": "sandbox", "sandbox_payouts": True})
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("admin"))
    monkeypatch.setattr(plaid_client, "hosted_link", lambda sub, redirect: {"link_token": "link-1", "hosted_link_url": "https://secure.plaid.com/hl/1"})
    monkeypatch.setattr(plaid_client, "linked_account", lambda token: {"public_token": "public-1", "account_id": "acc-1", "label": "Chase ••0000"} if token == "link-1" else None)
    monkeypatch.setattr(plaid_client, "exchange", lambda public: "access-1")
    state = {"payouts": [], "status": "pending"}

    def pay_out(access, account, amount, name, reference):
        state["payouts"].append((access, account, amount, name, reference))
        return {"id": "tr-1", "status": "pending"}
    monkeypatch.setattr(plaid_client, "pay_out", pay_out)
    monkeypatch.setattr(plaid_client, "get_transfer", lambda transfer_id: {"id": transfer_id, "status": state["status"]})
    return state


def linked(client):
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_p1"})
    assert client.get("/api/payouts").json()["status"] == "none"
    assert client.post("/api/payouts/onboard", json={}).json() == {"url": "https://secure.plaid.com/hl/1"}
    # Back from Plaid: the next look at payouts saves the account picked there
    assert client.get("/api/payouts").json()["bank"] == "Chase ••0000"
    return client


def test_sandbox_plaid_is_only_for_admins(as_user, payouts_ready, plaid, monkeypatch):
    assert as_user(ALICE).get("/api/payouts").json()["provider"] == "stripe"
    assert as_user(ADMIN).get("/api/payouts").json() == {"status": "none", "currency": "USD", "provider": "plaid", "bank": "", "test": True, "wise": None}
    # Sandbox keys alone offer nobody payouts, admins included: a test payout takes real ledger money to a pretend bank
    monkeypatch.setitem(plaid_client._keys, "sandbox_payouts", False)
    assert as_user(ADMIN).get("/api/payouts").json()["provider"] == "stripe"


def test_plaid_withdrawal_is_sent_once_and_settled_when_posted(as_user, plaid, monkeypatch):
    client = as_user(ADMIN)
    assert client.post("/api/withdraw", json={"amount": "10"}).status_code == 409  # no bank yet
    linked(client)
    assert client.get("/api/payouts").json() == {"status": "ready", "currency": "USD", "provider": "plaid", "bank": "Chase ••0000", "test": True, "wise": None}
    profile = ledger.get_item("USER#admin", "PROFILE")
    assert profile["bank"]["access"] == "access-1" and profile["bankLink"] == ""

    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    tx = result["transactions"][0]
    assert result["status"] == "pending" and result["balances"] == {"USD": "40.00"}
    assert tx["counterparty"] == "Chase ••0000" and tx["reference"] == "tr-1"
    assert plaid["payouts"] == [("access-1", "acc-1", Decimal("10"), "Ada Admin", tx["id"])]

    # Still on its way: later checks only read its status, never pay again
    monkeypatch.setattr(ledger, "pending", lambda sub, kind, older_than_seconds=60: original(sub, kind, 0))
    assert client.get("/api/me").json()["transactions"][0]["status"] == "pending"
    plaid["status"] = "posted"
    assert client.get("/api/me").json()["transactions"][0]["status"] == "paid"
    assert len(plaid["payouts"]) == 1 and ledger.balances("admin") == {"USD": Decimal("40")}


def test_refused_plaid_withdrawal_restores_balance(as_user, plaid, monkeypatch):
    def decline(*_):
        raise plaid_client.PlaidError("Plaid declined the withdrawal.", definitive=True)
    monkeypatch.setattr(plaid_client, "pay_out", decline)
    client = linked(as_user(ADMIN))
    assert client.post("/api/withdraw", json={"amount": "10"}).status_code == 502
    me = client.get("/api/me").json()
    assert me["balances"] == {"USD": "50.00"} and me["transactions"][0]["status"] == "failed"


def test_returned_plaid_withdrawal_is_restored_by_the_sweep(as_user, plaid, monkeypatch):
    client = linked(as_user(ADMIN))
    client.post("/api/withdraw", json={"amount": "10"})
    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    plaid["status"] = "returned"
    assert main.sweep_withdrawals()["failed"] == 1
    assert ledger.balances("admin") == {"USD": Decimal("50")}


def test_unknown_status_of_a_made_transfer_never_restores_the_balance(as_user, plaid, monkeypatch):
    client = linked(as_user(ADMIN))
    client.post("/api/withdraw", json={"amount": "10"})
    def refuse(_):
        raise plaid_client.PlaidError("INVALID_API_KEYS", definitive=True)
    monkeypatch.setattr(plaid_client, "get_transfer", refuse)
    monkeypatch.setattr(ledger, "all_pending", lambda queue, older_than_seconds=60: original_all(queue, 0))
    assert main.sweep_withdrawals()["pending"] == 1
    assert ledger.balances("admin") == {"USD": Decimal("40")}


def test_production_plaid_is_for_everyone(as_user, plaid, monkeypatch):
    monkeypatch.setattr(plaid_client, "_keys", {"client_id": "c", "secret": "s", "env": "production"})
    payouts = as_user(ALICE).get("/api/payouts").json()
    assert payouts["provider"] == "plaid" and payouts["test"] is False


def test_stripe_connect_off_is_explained_and_not_offered(as_user, payouts_ready, monkeypatch):
    def refuse(**_):
        raise stripe_client.StripeError(
            "You can only create new accounts if you've signed up for Connect, which you can do at "
            "https://dashboard.stripe.com/connect.", definitive=True)
    monkeypatch.setattr(stripe_client, "create_connected_account", refuse)
    monkeypatch.setattr(main, "_connect_off_until", 0.0)
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "US"})
    assert client.get("/api/payouts").json()["status"] == "none"
    response = client.post("/api/payouts/onboard")
    assert response.status_code == 503 and response.json()["detail"] == main.CONNECT_OFF
    assert client.get("/api/payouts").json()["status"] == "unavailable"
    # Connect switched on later: asked again once the pause is over
    monkeypatch.setattr(main, "_connect_off_until", 0.0)
    monkeypatch.setattr(stripe_client, "create_connected_account", lambda **_: {"id": "acct_2"})
    assert client.post("/api/payouts/onboard").json()["url"].endswith("acct_2")


def test_unfinished_connect_platform_profile_is_coming_soon(as_user, payouts_ready, monkeypatch):
    calls = []

    def refuse(**_):
        calls.append(1)
        raise stripe_client.StripeError(
            "You must complete your platform profile to use Connect and create live connected accounts. Visit your "
            "dashboard at https://dashboard.stripe.com/connect/accounts/overview to answer the questionnaire.", definitive=True)
    monkeypatch.setattr(stripe_client, "create_connected_account", refuse)
    monkeypatch.setattr(main, "_connect_off_until", 0.0)
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "US"})
    response = client.post("/api/payouts/onboard")
    assert response.status_code == 503 and response.json()["detail"] == "Bank withdrawals are coming soon."
    assert client.get("/api/payouts").json()["status"] == "unavailable"
    # Stripe isn't asked again during the pause
    assert client.post("/api/payouts/onboard").status_code == 503 and len(calls) == 1


def test_other_stripe_account_refusals_are_still_shown(as_user, payouts_ready, monkeypatch):
    def refuse(**_):
        raise stripe_client.StripeError("Country XX isn't supported.", definitive=True)
    monkeypatch.setattr(stripe_client, "create_connected_account", refuse)
    monkeypatch.setattr(main, "_connect_off_until", 0.0)
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "US"})
    response = client.post("/api/payouts/onboard")
    assert response.status_code == 502 and "isn't supported" in response.json()["detail"]
    assert client.get("/api/payouts").json()["status"] == "none"


def test_a_changed_plaid_secret_reaches_warm_instances(monkeypatch):
    secret = {"value": '{"client_id": "c", "secret": "s", "env": "sandbox"}'}
    class Secrets:
        def get_secret_value(self, SecretId):
            return {"SecretString": secret["value"]}
    monkeypatch.setattr(plaid_client.boto3, "client", lambda service: Secrets())
    monkeypatch.setattr(plaid_client, "_keys", None)
    clock = {"now": 1000.0}
    monkeypatch.setattr(plaid_client.time, "monotonic", lambda: clock["now"])
    assert plaid_client.env() == "sandbox"
    secret["value"] = '{"client_id": "c", "secret": "live", "env": "production"}'
    assert plaid_client.env() == "sandbox"  # read a moment ago
    clock["now"] += plaid_client.KEYS_FOR + 1
    assert plaid_client.env() == "production"


def test_rejected_plaid_keys_are_set_aside_until_the_secret_changes(as_user, payouts_ready, monkeypatch):
    monkeypatch.setattr(plaid_client, "_keys", {"client_id": "c", "secret": "sandbox-secret", "env": "production"})
    monkeypatch.setattr(plaid_client, "_keys_read", 10**9)
    monkeypatch.setattr(plaid_client, "_rejected", None)
    monkeypatch.setattr(plaid_client.time, "monotonic", lambda: 10**9)

    class Rejected:
        status_code = 400
        def json(self):
            return {"error_code": "INVALID_API_KEYS", "error_message": "invalid client_id or secret provided"}
    monkeypatch.setattr(plaid_client.httpx, "post", lambda *a, **k: Rejected())
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "US"})
    assert client.get("/api/payouts").json()["provider"] == "plaid"
    response = client.post("/api/payouts/onboard", json={})
    assert response.status_code == 502 and response.json()["detail"] == "Bank payouts aren't switched on yet."
    # Set aside: back on Stripe, with no Plaid error
    assert client.get("/api/payouts").json()["provider"] == "stripe"
    # Different keys saved: used again
    monkeypatch.setattr(plaid_client, "_keys", {"client_id": "c", "secret": "production-secret", "env": "production"})
    assert client.get("/api/payouts").json()["provider"] == "plaid"


def test_stock_markets_skip_symbols_yahoo_does_not_answer(monkeypatch):
    import httpx
    from app import stocks

    def fake_get(url, params):
        request = httpx.Request("GET", url)
        if "NVDA" not in url:
            return httpx.Response(404, request=request)
        return httpx.Response(200, request=request, json={"chart": {"result": [{
            "meta": {"regularMarketPrice": 110.0, "previousClose": 100.0, "currency": "USD", "fullExchangeName": "NasdaqGS"},
            "indicators": {"quote": [{"close": [100.0, None, 105.0, 110.0]}]},
        }]}})

    monkeypatch.setattr(stocks._http, "get", fake_get)
    monkeypatch.setattr(stocks, "_cache", {})
    client = TestClient(main.app)
    quotes = client.get("/api/stocks/markets?group=ai").json()["quotes"]
    assert [q["symbol"] for q in quotes] == ["NVDA"]
    assert round(quotes[0]["change"], 6) == 10 and quotes[0]["sparkline"] == [100.0, 105.0, 110.0]
    assert client.get("/api/stocks/markets?group=nope").status_code == 400
    assert client.get("/api/stocks/markets?group=index").status_code == 400


def stripe_app_signature(secret, user_id, account_id, stamp=None):
    import hashlib
    import hmac
    import json
    import time

    stamp = stamp or int(time.time())
    payload = json.dumps({"user_id": user_id, "account_id": account_id}, separators=(",", ":"))
    return f"t={stamp},v1=" + hmac.new(secret.encode(), f"{stamp}.{payload}".encode(), hashlib.sha256).hexdigest()


def test_stripe_app_needs_stripes_signature_for_lyrpays_account(as_user, monkeypatch):
    from app import stripe_app

    monkeypatch.setattr(stripe_app, "_secret", "absec_test")
    monkeypatch.setattr(stripe_client, "_platform", {"id": "acct_lyrpay", "country": "US", "currency": "USD"})
    monkeypatch.setattr(stripe_client, "checkout_for_payment", lambda _: {
        "id": "cs_test_app", "metadata": {"purpose": "lyrpay_topup", "user": "alice"}})
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("alice"))
    alice = as_user(ALICE)
    alice.get("/api/me")
    alice.post("/api/topup/confirm", json={"sessionId": "cs_test_app"})
    client = TestClient(main.app)
    body = {"user_id": "usr_1", "account_id": "acct_lyrpay", "payment": "pi_1"}

    unsigned = client.post("/api/stripe-app/payment", json=body)
    assert unsigned.status_code == 401 and unsigned.headers["access-control-allow-origin"] == "*"
    forged = client.post("/api/stripe-app/payment", json=body, headers={"Stripe-Signature": stripe_app_signature("wrong", "usr_1", "acct_lyrpay")})
    assert forged.status_code == 401
    stale = stripe_app_signature("absec_test", "usr_1", "acct_lyrpay", stamp=1)
    assert client.post("/api/stripe-app/payment", json=body, headers={"Stripe-Signature": stale}).status_code == 401
    other = {**body, "account_id": "acct_other"}
    signed_other = stripe_app_signature("absec_test", "usr_1", "acct_other")
    assert client.post("/api/stripe-app/payment", json=other, headers={"Stripe-Signature": signed_other}).status_code == 403

    signed = {"Stripe-Signature": stripe_app_signature("absec_test", "usr_1", "acct_lyrpay")}
    payment = client.post("/api/stripe-app/payment", json=body, headers=signed).json()
    assert payment["lyrpay"] and payment["status"] == "credited" and payment["user"]["name"] == "Alice"
    assert payment["balances"] == {"USD": "50.00"}
    overview = client.post("/api/stripe-app/overview", json=body, headers=signed).json()
    assert overview["totals"]["users"] == 1 and overview["recent"][0]["kind"] == "topup"

    preflight = client.options("/api/stripe-app/overview", headers={
        "Origin": "null", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,stripe-signature"})
    assert preflight.status_code == 204 and "stripe-signature" in preflight.headers["access-control-allow-headers"]


def pm_config(**on):
    return [{"is_default": True, **{k: {"available": True, "display_preference": {"value": v}} for k, v in on.items()}}]


def test_topup_methods_follow_country_and_dashboard(as_user, monkeypatch):
    from app import topup_methods

    monkeypatch.setattr(topup_methods, "_enabled_read", float("-inf"))
    monkeypatch.setattr(stripe_client, "payment_method_configurations",
                        lambda: pm_config(upi="on", ideal="off", amazon_pay="on", us_bank_account="on"))
    assert topup_methods.for_country("in")["local"][0] == {"type": "upi", "label": "UPI", "currency": "INR"}
    assert not topup_methods.for_country("IN")["cardsOnly"]
    # iDEAL is switched off in the Dashboard, so the Netherlands only gets methods open to everyone
    nl = topup_methods.for_country("NL")
    assert [m["type"] for m in nl["local"]] == ["amazon_pay"] and nl["cardsOnly"]
    assert topup_methods.for_country("PK")["cardsOnly"]
    assert [m["type"] for m in topup_methods.for_country("US")["local"]] == ["us_bank_account", "amazon_pay"]
    # No country chosen yet: nothing claimed about cards only
    assert not topup_methods.for_country("")["cardsOnly"]
    alice = as_user(ALICE)
    assert alice.get("/api/topup/methods").json()["country"] == ""


def test_local_method_opens_checkout_on_it_in_a_currency_it_takes(as_user, monkeypatch):
    from app import topup_methods

    monkeypatch.setattr(topup_methods, "_enabled_read", float("-inf"))
    monkeypatch.setattr(stripe_client, "payment_method_configurations",
                        lambda: pm_config(upi="on", alipay="on", wechat_pay="on"))
    monkeypatch.setattr(rates, "usd_rates", lambda: {"updated": "today", "rates": {"USD": 1, "EUR": 0.9, "INR": 80, "CNY": 7}})
    made = []
    monkeypatch.setattr(stripe_client, "create_checkout",
                        lambda **kw: made.append(kw) or {"id": "cs_local", "url": "https://checkout.stripe.com/x"})
    client = as_user(ALICE)

    def topup(amount, currency, pay_with):
        made.clear()
        response = client.post("/api/topup", json={"amount": amount, "currency": currency, "payWith": pay_with})
        return made[0] if made else response.json()["detail"]

    # WeChat Pay in yuan as it is; Alipay can't take euros, so it's charged in US dollars and the wallet still gets euros
    wechat = topup("70", "CNY", "wechat_pay")
    assert (wechat["pay_with"], wechat["currency"], wechat["amount"], wechat.get("credit")) == ("wechat_pay", "CNY", 70, None)
    alipay = topup("9", "EUR", "alipay")
    assert (alipay["pay_with"], alipay["currency"], alipay["amount"], alipay["credit"]) == ("alipay", "USD", 10, ("EUR", 9))
    # UPI takes rupees only, at most ₹100,000 a payment
    upi = topup("10", "USD", "upi")
    assert (upi["pay_with"], upi["currency"], upi["amount"], upi["credit"]) == ("upi", "INR", 800, ("USD", 10))
    assert "at most" in topup("2000", "USD", "upi")
    # Switched off in the Dashboard: refused, not a card-only page
    assert "isn't switched on" in topup("10", "EUR", "sepa_debit")
    # Cards: Checkout picks from everything switched on, as before
    assert "pay_with" not in topup("10", "USD", "")
    # Alipay and WeChat Pay are for customers in mainland China
    assert [m["type"] for m in topup_methods.for_country("HK", "HKD")["local"]] == []
    assert topup_methods.for_country("CN", "HKD")["local"][0] == {"type": "alipay", "label": "Alipay", "currency": "USD"}


def test_wechat_pay_checkout_shows_its_qr_code(monkeypatch):
    sent = {}
    monkeypatch.setattr(stripe_client, "_request", lambda method, path, data=None, **_: sent.update(data) or {})
    stripe_client.create_checkout(user_sub="alice", email="", amount=Decimal("70"), currency="CNY",
                                  origin="https://lyrpay.com", pay_with="wechat_pay")
    assert sent["payment_method_types[0]"] == "wechat_pay"
    assert sent["payment_method_options[wechat_pay][client]"] == "web"


def test_topup_methods_read_the_accounts_own_settings_not_an_apps(monkeypatch):
    from app import topup_methods

    app_config = {**pm_config()[0], "application": "ca_someapp"}
    own = pm_config(klarna="on", afterpay_clearpay="on", blik="on")[0]
    monkeypatch.setattr(topup_methods, "_enabled_read", float("-inf"))
    monkeypatch.setattr(stripe_client, "payment_method_configurations", lambda: [app_config, own])
    assert [m["type"] for m in topup_methods.for_country("GB")["local"]] == ["klarna", "afterpay_clearpay"]
    assert [m["type"] for m in topup_methods.for_country("PL")["local"]] == ["klarna", "blik"]
    assert topup_methods.for_country("DE")["local"][0] == {"type": "klarna", "label": "Klarna", "currency": ""}


def test_topup_methods_without_dashboard_access_claim_nothing(monkeypatch):
    from app import topup_methods

    def refused():
        raise stripe_client.StripeError("The provided key does not have the required permissions", definitive=True)

    monkeypatch.setattr(topup_methods, "_enabled", None)
    monkeypatch.setattr(topup_methods, "_enabled_read", float("-inf"))
    monkeypatch.setattr(stripe_client, "payment_method_configurations", refused)
    pk = topup_methods.for_country("PK")
    assert pk["local"] == [] and not pk["cardsOnly"]


def test_topup_in_a_currency_stripe_refuses_is_paid_in_usd(as_user, monkeypatch):
    monkeypatch.setattr(rates, "usd_rates", lambda: {"updated": "today", "rates": {"USD": 1, "EUR": 0.9, "XYZ": 300}})
    monkeypatch.setattr(stripe_client, "UNCHARGEABLE", set())
    calls = []

    def create_checkout(**kwargs):
        calls.append(kwargs)
        if kwargs["currency"] != "USD":
            raise stripe_client.StripeError("Invalid currency: xyz.", definitive=True)
        return {"id": "cs_test_xyz", "url": "https://checkout.stripe.com/x"}

    monkeypatch.setattr(stripe_client, "create_checkout", create_checkout)
    alice = as_user(ALICE)
    alice.get("/api/me")
    assert alice.post("/api/topup", json={"amount": "10000", "currency": "XYZ"}).status_code == 200
    # 10000 XYZ at 300 to the dollar, rounded up to a cent; the wallet is promised the XYZ amount
    assert calls[-1]["currency"] == "USD" and calls[-1]["amount"] == Decimal("33.34")
    assert calls[-1]["credit"] == ("XYZ", Decimal("10000.00"))
    # Remembered: the next top-up goes straight to US dollars, and the form says so
    alice.post("/api/topup", json={"amount": "10000", "currency": "XYZ"})
    assert [c["currency"] for c in calls] == ["XYZ", "USD", "USD"]
    assert alice.get("/api/topup/methods?currency=xyz").json()["chargedIn"] == "USD"
    assert alice.get("/api/topup/methods?currency=eur").json()["chargedIn"] == "EUR"

    paid = {**paid_session("alice", amount_total=3334), "metadata": {"credit_currency": "XYZ", "credit_amount": "10000.00"}}
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid)
    done = alice.post("/api/topup/confirm", json={"sessionId": "cs_test_xyz"}).json()
    assert done["credited"] and done["balances"]["XYZ"] == "10000.00"


def test_other_stripe_errors_are_not_paid_in_usd(as_user, monkeypatch):
    def create_checkout(**kwargs):
        raise stripe_client.StripeError("Your account cannot currently make live charges.", definitive=True)

    monkeypatch.setattr(stripe_client, "create_checkout", create_checkout)
    alice = as_user(ALICE)
    alice.get("/api/me")
    response = alice.post("/api/topup", json={"amount": "10", "currency": "EUR"})
    assert response.status_code == 502 and "EUR" not in stripe_client.UNCHARGEABLE


def test_waitlist_is_emailed_once_when_cards_go_live(as_user, monkeypatch):
    from app import lambda_handler
    monkeypatch.setattr(cards, "_status", (time.time(), False))
    for person, country in ((ALICE, "US"), (CAROL, "GB")):
        as_user(person).post("/api/cards/waitlist")
        ledger.update_profile(person.sub, country=country)
    as_user(BOB).get("/api/cards")  # opened the tab but didn't join
    sent = []
    monkeypatch.setattr(mail, "send", lambda to, subject, *rest, **kw: sent.append((to, subject)))
    assert lambda_handler.handler({"warm": True}, None) == {"warm": True, "cardsLive": False}
    assert sent == []

    monkeypatch.setattr(cards, "_status", (time.time(), True))
    monkeypatch.setattr(stripe_client, "platform", lambda: {"id": "acct", "country": "US", "currency": "USD"})
    assert lambda_handler.handler({"warm": True}, None)["waitlist"] == {"sent": 2, "skipped": 0}
    assert sorted(sent) == sorted([(ALICE.email, "Your Lyrpay Visa card is ready to get"), (CAROL.email, "Lyrpay cards have launched")])
    assert lambda_handler.handler({"warm": True}, None)["waitlist"] == {"done": True}
    assert len(sent) == 2


def test_overlapping_checks_never_write_off_a_withdrawal(as_user, payouts_ready, monkeypatch):
    """The tracking page, the wallet and the sweep may all ask about one withdrawal at once. Stripe answers a clash with
    "another request is using this idempotency key" (409): that is no refusal, so the withdrawal must stay pending."""
    calls = []

    def clash(account, amount, currency, reference, attempt=0):
        calls.append(attempt)
        raise stripe_client.StripeError("There is currently another in-progress request using this Idempotent Key",
                                        definitive=False, code="idempotency_key_in_use")
    monkeypatch.setattr(stripe_client, "transfer_to", clash)
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_w9"})
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    assert result["status"] == "pending" and result["balances"] == {"USD": "40.00"}
    number = ledger.tracking_number(result["transactions"][0]["id"])
    assert client.get(f"/api/track/{number}").json()["tx"]["status"] == "pending"

    # With the lock on, a second look moments later doesn't ask Stripe again
    monkeypatch.setattr(ledger, "CHECK_LOCK_SECONDS", 30)
    asked = len(calls)
    assert client.get(f"/api/track/{number}").json()["tx"]["status"] == "pending"
    assert len(calls) == asked
    assert client.get("/api/me").json()["balances"] == {"USD": "40.00"}


def test_stripe_clash_and_rate_limit_are_not_refusals(monkeypatch):
    import httpx
    for status, code in ((409, "idempotency_key_in_use"), (429, "rate_limit"), (400, "balance_insufficient")):
        monkeypatch.setattr(stripe_client, "secret_key", lambda: "sk_test")
        monkeypatch.setattr(httpx, "request", lambda *a, status=status, code=code, **k: httpx.Response(status, json={"error": {"message": "x", "code": code}}))
        try:
            stripe_client._request("POST", "/transfers", {})
        except stripe_client.StripeError as error:
            assert error.definitive is (status == 400), (status, code)


def test_short_stripe_balance_sends_at_once_from_the_persons_top_up(as_user, payouts_ready, monkeypatch):
    """With Lyrpay's available balance too low, the withdrawal is paid from the person's own card top-up
    (source_transaction): Stripe makes the transfer at once and funds it when the top-up clears."""
    made = []

    def transfer(account, amount, currency, reference, attempt=0, source_transaction=None):
        if not source_transaction:
            raise stripe_client.StripeError("Insufficient funds in Stripe account.", definitive=True, code="balance_insufficient")
        if source_transaction == "ch_small":
            raise stripe_client.StripeError("The source_transaction amount is too small.", definitive=True)
        made.append((amount, source_transaction))
        return {"id": "tr_from_topup"}
    charges = {"cs_test_src2": {"id": "ch_big", "amount": 5000, "currency": "usd"},
               "cs_test_src1": {"id": "ch_small", "amount": 5000, "currency": "usd"}}
    monkeypatch.setattr(stripe_client, "transfer_to", transfer)
    monkeypatch.setattr(stripe_client, "checkout_charge", lambda session: charges.get(session))
    client = as_user(ALICE)
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_src2"})
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: {**paid_session("alice"), "id": "cs_test_src1"})
    client.post("/api/topup/confirm", json={"sessionId": "cs_test_src1"})  # newest: Stripe says it can't fund more
    client.patch("/api/me", json={"country": "US"})
    client.post("/api/payouts/onboard")
    result = client.post("/api/withdraw", json={"amount": "10"}).json()
    assert result["status"] == "pending" and made == [(Decimal("10"), "ch_big")]
    line = client.get("/api/me").json()["transactions"][0]
    # The person sees it was handed over, never the provider or its reference
    assert line["sent"] is True and "reference" not in line and "rail" not in line


def test_provider_details_are_for_the_super_admin_only(as_user, payouts_ready, monkeypatch):
    monkeypatch.setattr(stripe_client, "transfer_to", lambda *a, **k: {"id": "tr_admin"})
    monkeypatch.setattr(stripe_client, "get_checkout", lambda _: paid_session("admin"))
    admin = as_user(ADMIN)
    admin.post("/api/topup/confirm", json={"sessionId": "cs_test_adm"})
    admin.patch("/api/me", json={"country": "US"})
    admin.post("/api/payouts/onboard")
    admin.post("/api/withdraw", json={"amount": "10"})
    line = admin.get("/api/me").json()["transactions"][0]
    assert line["reference"] == "tr_admin" and line["sent"] is True
    tracked = admin.get(f"/api/track/{ledger.tracking_number(line['id'])}").json()["tx"]
    assert tracked["reference"] == "tr_admin"
