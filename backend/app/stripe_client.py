import os
import re
from decimal import Decimal

import boto3
import httpx

from app.money import THREE_DECIMAL, from_minor, to_minor

API = "https://api.stripe.com/v1"
SECRET_ID = os.getenv("STRIPE_SECRET_ID", "lyrpay/stripe")

_key: str | None = None


class StripeError(RuntimeError):
    """definitive: Stripe answered and refused (4xx). Otherwise the outcome is unknown and the call may have worked."""

    def __init__(self, message: str, definitive: bool, code: str = ""):
        super().__init__(message)
        self.definitive = definitive
        self.code = code  # Stripe's error code, like balance_insufficient


def secret_key() -> str | None:
    """The Stripe secret key: STRIPE_SECRET_KEY locally, else the lyrpay/stripe secret. None until one is set."""
    global _key
    if _key is None:
        _key = os.getenv("STRIPE_SECRET_KEY") or ""
        if not _key:
            try:
                _key = boto3.client("secretsmanager").get_secret_value(SecretId=SECRET_ID)["SecretString"].strip()
            except Exception:
                _key = None  # look again next time, so a secret added later is picked up
                return None
    return _key or None


def _request(
    method: str, path: str, data: dict | None = None, idempotency_key: str | None = None, params: dict | None = None,
    version: str | None = None, account: str | None = None,
) -> dict:
    """account: a connected account to act as (the Stripe-Account header), e.g. for its balance or its payouts."""
    key = secret_key()
    if not key:
        raise StripeError("Payments aren't switched on yet.", definitive=True)
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    if version:
        headers["Stripe-Version"] = version
    if account:
        headers["Stripe-Account"] = account
    try:
        response = httpx.request(method, f"{API}{path}", params=params, data=data, auth=(key, ""), headers=headers, timeout=20)
        body = response.json()
    except (httpx.HTTPError, ValueError):
        raise StripeError("Stripe didn't answer in time.", definitive=False)
    if response.status_code == 401:
        global _key
        _key = None  # rejected key: read the secret again next time, so a corrected one is picked up
    if response.status_code >= 400:
        error = body.get("error", {})
        code = error.get("code", "")
        # A clash with a request still in flight (409, idempotency_key_in_use), a lock timeout or a rate limit (429) says
        # nothing about whether the request would work: the outcome is unknown, so it must be asked again, never written off
        busy = response.status_code in (409, 429) or code in ("idempotency_key_in_use", "lock_timeout", "rate_limit")
        raise StripeError(error.get("message", "Stripe declined the request."),
                          definitive=response.status_code < 500 and not busy, code=code)
    return body


def stripe_amount(amount: Decimal, currency: str) -> int:
    minor = to_minor(amount, currency)
    # Stripe takes three-decimal currencies in minor units but only to the nearest 10
    return minor - minor % 10 if currency.upper() in THREE_DECIMAL else minor


# Currencies Stripe can't charge in, so the person pays the US dollar equivalent. Seeded with ones Stripe doesn't
# offer, and added to whenever Stripe refuses a currency ("Invalid currency")
UNCHARGEABLE = {"BTN", "CUP", "ERN", "IRR", "IQD", "KPW", "LYD", "SDG", "SSP", "SYP", "TMT", "VES"}
INVALID_CURRENCY = re.compile(r"invalid currency", re.IGNORECASE)


def chargeable(currency: str) -> bool:
    return currency.upper() not in UNCHARGEABLE


def create_checkout(*, user_sub: str, email: str, amount: Decimal, currency: str, origin: str, coupon: str = "",
                    credit: tuple[str, Decimal] | None = None, return_path: str = "/", pay_with: str = "",
                    customer: str = "") -> dict:
    """customer: the person's Stripe customer. Checkout then shows the cards they saved and offers to save a new one.
    credit: the currency and amount to put in the wallet, when the payment is in another currency (a currency
    Stripe can't charge paid in US dollars, or one a local method can't take).
    pay_with: the one payment method type to offer, when the person chose a local method (Alipay, WeChat Pay, UPI).
    Without it Checkout offers every method switched on in the Stripe dashboard that fits the currency and the
    payer's location, and hides local methods from anyone it doesn't place in their country."""
    data = {
        "mode": "payment",
        "client_reference_id": user_sub,
        "line_items[0][quantity]": 1,
        "line_items[0][price_data][currency]": currency.lower(),
        "line_items[0][price_data][unit_amount]": stripe_amount(amount, currency),
        "line_items[0][price_data][product_data][name]": "Lyrpay balance top-up",
        "metadata[user]": user_sub,
        "metadata[purpose]": "lyrpay_topup",
        # return_path: the page to come back to (the wallet, or a Lyr app payment being topped up for)
        "success_url": f"{origin}{return_path}?topup={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{origin}{return_path}?topup=cancelled",
    }
    if customer:
        data["customer"] = customer
        data["saved_payment_method_options[payment_method_save]"] = "enabled"
        for i, shown in enumerate(("always", "limited", "unspecified")):
            data[f"saved_payment_method_options[allow_redisplay_filters][{i}]"] = shown
    elif email:
        data["customer_email"] = email
    if pay_with:
        data["payment_method_types[0]"] = pay_with
        if pay_with == "wechat_pay":
            # Checkout shows a QR code to scan with the WeChat app
            data["payment_method_options[wechat_pay][client]"] = "web"
    if coupon:
        # Read back when the payment is confirmed, to add the promo code's bonus
        data["metadata[coupon]"] = coupon
    if credit:
        data["metadata[credit_currency]"], data["metadata[credit_amount]"] = credit[0], str(credit[1])
        data["line_items[0][price_data][product_data][name]"] = f"Lyrpay balance top-up: {credit[1]} {credit[0]}"
    return _request("POST", "/checkout/sessions", data)


# Saved cards: Stripe keeps them on a customer made for the person. Lyrpay only ever sees the brand and last digits

def create_customer(user_sub: str, email: str) -> str:
    data = {"metadata[user]": user_sub}
    if email:
        data["email"] = email
    return _request("POST", "/customers", data, idempotency_key=f"lyrpay-customer-{user_sub}")["id"]


def saved_cards(customer: str) -> list[dict]:
    found = _request("GET", f"/customers/{customer}/payment_methods", params={"type": "card", "limit": 20})["data"]
    return [{"id": m["id"], "brand": m["card"].get("brand", "card"), "last4": m["card"].get("last4", ""),
             "expMonth": m["card"].get("exp_month"), "expYear": m["card"].get("exp_year")} for m in found]


def saved_banks(customer: str) -> list[dict]:
    found = _request("GET", f"/customers/{customer}/payment_methods", params={"type": "us_bank_account", "limit": 20})["data"]
    return [{"id": m["id"], "name": m["us_bank_account"].get("bank_name") or "Bank account",
             "last4": m["us_bank_account"].get("last4", "")} for m in found]


# The version whose embedded page Stripe.js "endive" mounts (frontend lib/stripe.ts loads that one)
EMBEDDED_VERSION = "2026-12-16.endive"


def method_setup(customer: str, user_sub: str, origin: str, kind: str = "card", embedded: bool = False) -> dict:
    """Save a card (or link a US bank, kind="us_bank_account") without paying: {url} of Stripe's page, or, embedded in
    Lyrpay's own, {clientSecret}. Nothing is charged."""
    back = "card" if kind == "card" else "bank"
    data = {
        "mode": "setup", "customer": customer, "client_reference_id": user_sub, "payment_method_types[0]": kind,
        "metadata[user]": user_sub, "metadata[purpose]": f"lyrpay_{back}",
    }
    if kind == "us_bank_account":
        data["payment_method_options[us_bank_account][financial_connections][permissions][0]"] = "payment_method"
    if embedded:
        session = _request("POST", "/checkout/sessions", {
            **data, "ui_mode": "embedded_page", "redirect_on_completion": "if_required", "return_url": f"{origin}/?linked={back}",
        }, version=EMBEDDED_VERSION)
        return {"clientSecret": session["client_secret"]}
    return {"url": _request("POST", "/checkout/sessions", {
        **data, "success_url": f"{origin}/?linked={back}", "cancel_url": f"{origin}/?linked=cancelled"})["url"]}


# One tap: a saved card or bank charged without Stripe's page. Made first and confirmed after, so Lyrpay has written the
# payment down before any money moves (ledger.open_charge) and always finds out how it ended

ONE_TAP = "lyrpay_onetap"


def create_saved_payment(*, customer: str, method: str, kind: str, user_sub: str, amount: Decimal, currency: str,
                         credit: tuple[str, Decimal], coupon: str, key: str) -> dict:
    data = {
        "customer": customer, "payment_method": method, "payment_method_types[0]": kind,
        "amount": stripe_amount(amount, currency), "currency": currency.lower(), "description": "Lyrpay balance top-up",
        "metadata[user]": user_sub, "metadata[purpose]": ONE_TAP,
        "metadata[credit_currency]": credit[0], "metadata[credit_amount]": str(credit[1]),
    }
    if coupon:
        data["metadata[coupon]"] = coupon
    return _request("POST", "/payment_intents", data, idempotency_key=f"lyrpay-onetap-{user_sub}-{key}")


def confirm_saved_payment(intent_id: str, return_url: str) -> dict:
    return _request("POST", f"/payment_intents/{intent_id}/confirm", {"return_url": return_url},
                    idempotency_key=f"lyrpay-onetap-confirm-{intent_id}")


def cancel_payment(intent_id: str) -> dict:
    return _request("POST", f"/payment_intents/{intent_id}/cancel")


def forget_card(card_id: str):
    _request("POST", f"/payment_methods/{card_id}/detach")


def get_checkout(session_id: str) -> dict:
    return _request("GET", f"/checkout/sessions/{session_id}")


def checkout_for_payment(intent_id: str) -> dict | None:
    """The Checkout session a payment was made through, if any."""
    sessions = _request("GET", "/checkout/sessions", params={"payment_intent": intent_id, "limit": 1})["data"]
    return sessions[0] if sessions else None


def payment_method_configurations() -> list[dict]:
    """The Dashboard's payment method settings: for each method, whether it's available and switched on."""
    return _request("GET", "/payment_method_configurations", params={"limit": 20})["data"]


def get_payment_intent(intent_id: str) -> dict:
    """A bank debit's payment: 'processing' while it's on its way, back to 'requires_payment_method' if the bank refused."""
    return _request("GET", f"/payment_intents/{intent_id}")


# Withdrawals: each person gets a Stripe Connect Express account, where Stripe collects their identity and
# bank details. A withdrawal moves money from the platform balance to that account, and Stripe pays it out
# to their bank on its usual schedule.

_platform: dict | None = None


def platform() -> dict:
    """The platform's own country and settlement currency; withdrawals are made in that currency."""
    global _platform
    if _platform is None:
        account = _request("GET", "/account")
        _platform = {"id": account["id"], "country": account["country"], "currency": account["default_currency"].upper()}
    return _platform


def create_connected_account(*, user_sub: str, email: str, country: str) -> dict:
    data = {
        "type": "express",
        "country": country,
        "capabilities[transfers][requested]": "true",
        "metadata[user]": user_sub,
    }
    if email:
        data["email"] = email
    # Outside the platform's country, accounts can only receive transfers (Stripe's recipient agreement)
    if country != platform()["country"]:
        data["tos_acceptance[service_agreement]"] = "recipient"
    return _request("POST", "/accounts", data, idempotency_key=f"lyrpay-account-{user_sub}-{country}")


def get_account(account_id: str) -> dict:
    return _request("GET", f"/accounts/{account_id}")


def onboarding_link(account_id: str, origin: str) -> str:
    return _request("POST", "/account_links", {
        "account": account_id,
        "type": "account_onboarding",
        "refresh_url": f"{origin}/?payouts=refresh",
        "return_url": f"{origin}/?payouts=done",
    })["url"]


def transfer_to(account_id: str, amount: Decimal, currency: str, reference: str, attempt: int = 0,
                source_transaction: str | None = None) -> dict:
    """attempt: a fresh key for each try after Stripe was short of funds, since Stripe replays a key's answer for 24 hours.
    source_transaction: a charge (a card top-up) to pay it from. Stripe then makes the transfer at once, even before the
    charge's money is available, and the funds reach the account when the charge clears."""
    data = {
        "amount": stripe_amount(amount, currency),
        "currency": currency.lower(),
        "destination": account_id,
        "metadata[lyrpay_tx]": reference,
    }
    key = f"lyrpay-withdraw-{reference}" + (f"-{attempt}" if attempt else "")
    if source_transaction:
        data["source_transaction"] = source_transaction
        key = f"lyrpay-withdraw-{reference}-src-{source_transaction}"
    return _request("POST", "/transfers", data, idempotency_key=key)


# Instant payouts (docs.stripe.com/connect/instant-payouts): after the transfer, Stripe can pay the connected account's
# eligible debit card or bank in minutes instead of on its usual schedule, for a fee Stripe charges the platform

def instant_destination(account_id: str, currency: str) -> str | None:
    """The person's debit card or bank account that takes instant payouts in `currency`: the default one first."""
    found = _request("GET", f"/accounts/{account_id}/external_accounts", params={"limit": 10})["data"]
    eligible = [x for x in found if "instant" in (x.get("available_payout_methods") or [])
                and str(x.get("currency", "")).upper() == currency.upper()]
    eligible.sort(key=lambda x: not x.get("default_for_currency"))
    return eligible[0]["id"] if eligible else None


def instant_available(account_id: str, currency: str) -> Decimal:
    """How much of the connected account's balance in `currency` Stripe can pay out instantly right now."""
    balance = _request("GET", "/balance", account=account_id)
    minor = sum(b["amount"] for b in balance.get("instant_available") or [] if b.get("currency") == currency.lower())
    return from_minor(minor, currency)


def instant_payout(account_id: str, amount: Decimal, currency: str, destination: str, reference: str) -> dict:
    return _request("POST", "/payouts", {
        "amount": stripe_amount(amount, currency), "currency": currency.lower(), "method": "instant",
        "destination": destination, "metadata[lyrpay_tx]": reference,
    }, idempotency_key=f"lyrpay-instant-{reference}", account=account_id)


def reverse_transfer(transfer_id: str, amount: Decimal, currency: str, reference: str) -> dict:
    """Take part of a transfer back from the connected account to the platform (the instant payout fee)."""
    return _request("POST", f"/transfers/{transfer_id}/reversals", {
        "amount": stripe_amount(amount, currency), "metadata[lyrpay_tx]": reference,
    }, idempotency_key=f"lyrpay-instant-fee-{reference}")


def checkout_charge(session_id: str) -> dict | None:
    """The charge behind a paid Checkout session or one-tap payment (pi_): {id, amount (minor units), currency}, or None
    (unpaid, no charge)."""
    if session_id.startswith("pi_"):
        intent = _request("GET", f"/payment_intents/{session_id}", params={"expand[]": "latest_charge"})
    else:
        intent = _request("GET", f"/checkout/sessions/{session_id}",
                          params={"expand[]": "payment_intent.latest_charge"}).get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    if not isinstance(charge, dict) or charge.get("status") != "succeeded":
        return None
    return {"id": charge["id"], "amount": charge["amount"] - charge.get("amount_refunded", 0), "currency": charge["currency"]}


def find_transfer(account_id: str, reference: str) -> dict | None:
    """The transfer made for a Lyrpay withdrawal, if Stripe has one. Checked before any retry, since
    idempotency keys only last 24 hours."""
    transfers = _request("GET", "/transfers", params={"destination": account_id, "limit": 100})["data"]
    return next((t for t in transfers if t.get("metadata", {}).get("lyrpay_tx") == reference), None)


def get_transfer(transfer_id: str) -> dict:
    return _request("GET", f"/transfers/{transfer_id}")


def take_back_transfer(transfer_id: str, reference: str) -> dict:
    """Bring what's left of a transfer back to the platform, after the bank refused the payout: Stripe returns a refused
    payout to the connected account, not to Lyrpay."""
    return _request("POST", f"/transfers/{transfer_id}/reversals", {"metadata[lyrpay_tx]": reference},
                    idempotency_key=f"lyrpay-withdraw-back-{reference}")


def payout_outcome(transfer: dict, payout_id: str = "") -> str:
    """Whether a withdrawal's transfer has reached the person's bank: 'paid', 'failed' (the bank refused it) or 'moving'.
    payout_id: the instant payout made for it, if any. Otherwise it's the automatic payout that includes the transfer."""
    account = transfer["destination"]
    if payout_id:
        status = _request("GET", f"/payouts/{payout_id}", account=account)["status"]
        if status in ("paid", "failed"):
            return status
        if status != "canceled":
            return "moving"
    # Newest first. A cancelled payout went nowhere: its money waits for the next one
    payouts = [p for p in _request("GET", "/payouts", params={"created[gte]": transfer["created"], "limit": 100},
                                   account=account)["data"] if p["status"] != "canceled"]
    found = ""
    for payout in payouts:
        if not payout.get("automatic"):
            continue  # Stripe lists what a payout includes only for automatic ones
        lines = _request("GET", "/balance_transactions", params={"payout": payout["id"], "limit": 100}, account=account)["data"]
        if any(line.get("source") == transfer["destination_payment"] for line in lines):
            found = payout["status"]
            break
    if found == "paid":
        return "paid"
    if found in ("", "failed"):
        # Paid out by hand from Stripe's page, or sent again after a refusal: it has arrived once every payout since is
        # paid and nothing is left on the connected account
        since = []
        for payout in payouts:
            if payout["status"] == "failed":
                break
            since.append(payout["status"])
        if since and all(status == "paid" for status in since):
            balance = _request("GET", "/balance", account=account)
            if not any(b["amount"] > 0 for b in balance.get("available", []) + balance.get("pending", [])):
                return "paid"
    return "failed" if found == "failed" else "moving"


# Cards: Stripe Issuing makes Visa cards that spend from the Lyrpay balance (cards.py). It must be switched on for the
# Stripe account first (Stripe reviews the business), and cardholders live in the platform's country.

def issuing_enabled() -> tuple[bool, str]:
    """(on, Stripe's reason when it refuses), e.g. Issuing not approved yet or the key lacking Issuing permissions."""
    try:
        _request("GET", "/issuing/cards", params={"limit": 1})
        return True, ""
    except StripeError as error:
        if error.definitive:
            return False, f"Stripe refused: {error}"
        raise


def create_cardholder(*, user_sub: str, name: str, first_name: str, last_name: str, email: str, phone: str,
                      address: dict, dob: dict, ip: str, user_agent: str, accepted_at: int) -> dict:
    data = {
        "type": "individual", "name": name, "status": "active", "metadata[user]": user_sub,
        "individual[first_name]": first_name, "individual[last_name]": last_name,
        "individual[dob][day]": dob["day"], "individual[dob][month]": dob["month"], "individual[dob][year]": dob["year"],
        "individual[card_issuing][user_terms_acceptance][date]": accepted_at,
        "individual[card_issuing][user_terms_acceptance][ip]": ip,
        "individual[card_issuing][user_terms_acceptance][user_agent]": user_agent[:500],
        **{f"billing[address][{k}]": v for k, v in address.items() if v},
    }
    if email:
        data["email"] = email
    if phone:
        data["phone_number"] = phone
    return _request("POST", "/issuing/cardholders", data, idempotency_key=f"lyrpay-cardholder-{user_sub}")


def create_card(*, user_sub: str, cardholder: str, currency: str, per_authorization_limit: int) -> dict:
    return _request("POST", "/issuing/cards", {
        "cardholder": cardholder, "currency": currency.lower(), "type": "virtual", "status": "active",
        "metadata[user]": user_sub,
        "spending_controls[spending_limits][0][amount]": per_authorization_limit,
        "spending_controls[spending_limits][0][interval]": "per_authorization",
    })


def set_card_status(card_id: str, status: str) -> dict:
    return _request("POST", f"/issuing/cards/{card_id}", {"status": status})


def card_ephemeral_key(card_id: str, nonce: str) -> dict:
    """A short-lived key for Stripe.js to show the card's number and CVC in Stripe's own frames."""
    return _request("POST", "/ephemeral_keys", {"issuing_card": card_id, "nonce": nonce}, version=EPHEMERAL_KEY_VERSION)


EPHEMERAL_KEY_VERSION = "2024-06-20"
