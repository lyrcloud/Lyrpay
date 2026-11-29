from decimal import Decimal

import pytest

from app import ledger, main, money_routes, stripe_client, topup_methods, wise_client
from tests.test_api import ALICE, as_user, aws  # noqa: F401  (fixtures)

EUR_DETAILS = {"currency": "EUR", "title": "EUR", "options": [
    {"type": "LOCAL", "title": "Local transfer", "rows": [{"label": "IBAN", "value": "BE00 0000 0000 0000", "type": "IBAN"}]}]}
USD_DETAILS = {"currency": "USD", "title": "USD", "options": [
    {"type": "LOCAL", "title": "ACH / wire", "rows": [{"label": "Account number", "value": "123456789", "type": "ACCOUNT_NUMBER"}]},
    {"type": "INTERNATIONAL", "title": "SWIFT", "rows": [{"label": "SWIFT / BIC", "value": "CMFGUS33", "type": "BIC"}]}]}


@pytest.fixture
def money(monkeypatch):
    """Wise live with EUR and USD account details; Stripe cards on, nothing local switched on; PayPal and dLocal off."""
    state = {"deposits": []}
    monkeypatch.setattr(wise_client, "env", lambda: "live")
    monkeypatch.setattr(wise_client, "source", lambda: "USD")
    monkeypatch.setattr(wise_client, "account_details", lambda: [EUR_DETAILS, USD_DETAILS])
    monkeypatch.setattr(wise_client, "receive_currencies", lambda: {"EUR", "USD"})
    monkeypatch.setattr(wise_client, "route_open", lambda code: code != "BDT")
    monkeypatch.setattr(wise_client, "balances", lambda: [{"id": 1, "currency": "EUR"}])
    monkeypatch.setattr(wise_client, "deposits", lambda *args: state["deposits"])
    monkeypatch.setattr(stripe_client, "secret_key", lambda: "sk_test")
    monkeypatch.setattr(stripe_client, "chargeable", lambda code: code in ("USD", "EUR", "GBP"))
    monkeypatch.setattr(topup_methods, "enabled", lambda: {"apple_pay"})
    monkeypatch.setattr(main, "paypal_topups", lambda email: False)
    monkeypatch.setattr(main, "dlocal_topups", lambda email: False)
    monkeypatch.setattr(main, "payouts_main", lambda user, profile: {"status": "none", "currency": "USD", "provider": "stripe"})
    monkeypatch.setattr(main.rates, "usd_rates", lambda: {"updated": "today", "rates": {"USD": 1, "EUR": 0.9, "BDT": 120}})
    return state


def test_bank_transfer_leads_where_lyrpay_has_local_details(as_user, money):
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "DE", "currency": "EUR"})
    routes = client.get("/api/money/routes?currency=EUR&amount=500").json()["routes"]
    assert routes[0]["id"] == "wise_bank" and routes[0]["recommended"]
    assert routes[0]["title"] == "Bank transfer in EUR" and routes[0]["fee"] == "No fee"
    assert [r["id"] for r in routes] == ["wise_bank", "card"]


def test_small_amounts_lead_with_card(as_user, money):
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "US", "currency": "USD"})
    routes = client.get("/api/money/routes?currency=USD&amount=5").json()["routes"]
    assert routes[0]["id"] == "card"


def test_country_without_local_details_gets_usd_swift(as_user, money):
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "BD", "currency": "BDT"})
    routes = client.get("/api/money/routes?currency=BDT&amount=300").json()["routes"]
    bank = next(r for r in routes if r["id"] == "wise_bank")
    assert bank["currency"] == "USD" and bank["speed"] == "1–3 business days"
    shown = client.get("/api/topup/bank").json()
    assert shown["currency"] == "USD" and shown["options"][1]["type"] == "INTERNATIONAL"
    assert ledger.DEPOSIT_REFERENCE.fullmatch(shown["reference"])
    assert client.get("/api/topup/bank").json()["reference"] == shown["reference"]  # kept, not remade


def test_withdraw_prefers_own_currency_through_wise(as_user, money):
    client = as_user(ALICE)
    client.patch("/api/me", json={"country": "DE", "currency": "EUR"})
    routes = client.get("/api/money/routes?direction=withdraw&currency=EUR").json()["routes"]
    assert (routes[0]["id"], routes[0]["currency"]) == ("wise_payout", "EUR")
    client.patch("/api/me", json={"country": "BD", "currency": "BDT"})
    routes = client.get("/api/money/routes?direction=withdraw&currency=USD").json()["routes"]
    assert {(r["id"], r["currency"]) for r in routes} == {("wise_payout", "USD"), ("bank_payout", "USD")}


def test_deposit_with_reference_is_credited_once(as_user, money):
    client = as_user(ALICE)
    reference = client.get("/api/topup/bank?currency=EUR").json()["reference"]
    money["deposits"] = [
        {"id": "DEPOSIT-1", "amount": Decimal("250.00"), "currency": "EUR", "reference": f"lyrpay {reference.lower()}",
         "sender": "Alice Example", "at": "2026-11-28T10:00:00Z"},
        {"id": "DEPOSIT-2", "amount": Decimal("9.00"), "currency": "EUR", "reference": "rent", "sender": "Someone", "at": ""},
    ]
    found = client.post("/api/topup/bank/check").json()
    assert found["found"] == 1 and found["balances"] == {"EUR": "250.00"}
    assert found["transactions"][0]["counterparty"] == "Bank transfer"
    assert ledger.get_item("WISEIN#DEPOSIT-2", "UNMATCHED")["sender"] == "Someone"
    assert main.scan_bank_deposits()["credited"] == 0  # the sweep finds nothing new
    assert client.get("/api/me").json()["balances"] == {"EUR": "250.00"}


def test_history_lifts_a_used_route():
    card = money_routes.Route("card", "Card", "card", "Stripe", "instant", "card", "USD")
    paypal = money_routes.Route("paypal", "PayPal", "wallet", "PayPal", "instant", "card", "USD")
    assert money_routes.rank([card, paypal], home="USD", wanted="USD")[0]["id"] == "card"
    assert money_routes.rank([card, paypal], home="USD", wanted="USD", used={"paypal"})[0]["id"] == "paypal"
