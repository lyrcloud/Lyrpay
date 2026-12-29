import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app import admin_ops, btc_rewards, cards, identity, dlocal_client, kyc, ledger, limits, lithic_client, merchants, lyrbot, mail, money_routes, pay_requests, paypal_client, plaid_client, rates, rewards, stocks, stripe_app, stripe_client, topup_methods, wise_client
from app.auth import User, current_user
from app.money import exponent, from_minor, parse_amount, quantize

# Spread on currency conversions, in basis points (50 = 0.5%)
FX_FEE_BPS = Decimal(os.getenv("FX_FEE_BPS", "50"))
ALLOWED_ORIGINS = [o for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").split(",") if o]
# Super admins: verified emails that can open the admin overview
MIN_TOPUP_USD = Decimal("0.50")
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "lyrclouds@gmail.com").split(",") if e.strip()}
CURRENCY = re.compile(r"^[A-Z]{3}$")
PHONE = re.compile(r"^\+[1-9]\d{7,14}$")

logger = logging.getLogger("lyrpay")

app = FastAPI(title="Lyrpay API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PATCH", "PUT"],
    allow_headers=["authorization", "content-type"],
)


STRIPE_APP_PATH = "/api/stripe-app/"


@app.middleware("http")
async def stripe_app_cors(request: Request, call_next):
    """The Stripe App runs in a sandboxed frame in the Stripe Dashboard (origin "null"), so its endpoints answer any
    origin; they need Stripe's signature instead of a sign-in, which a browser can't add on its own."""
    if not request.url.path.startswith(STRIPE_APP_PATH):
        return await call_next(request)
    headers = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS",
               "Access-Control-Allow-Headers": "content-type, stripe-signature", "Access-Control-Max-Age": "600"}
    if request.method == "OPTIONS":
        return HTMLResponse("", status_code=204, headers=headers)
    response = await call_next(request)
    response.headers.update(headers)
    return response


# CloudFront adds this header, holding a generated secret (template.yaml, OriginVerifySecret), to every request it
# forwards. The Lambda's own URL is public, so without the check anyone could call it directly, around CloudFront
# and its security headers, and claim any address in CloudFront-Viewer-Address to dodge the per-visitor limits.
# Unset (local runs, tests, the first half of the deploy that turns it on): not checked.
ORIGIN_VERIFY = os.getenv("ORIGIN_VERIFY", "")
ORIGIN_HEADER = "x-lyrpay-origin"


@app.middleware("http")
async def only_through_cloudfront(request: Request, call_next):
    # Registered last, so it runs first: nothing else sees a request that didn't come through CloudFront
    if ORIGIN_VERIFY and not secrets.compare_digest(request.headers.get(ORIGIN_HEADER, "").encode(), ORIGIN_VERIFY.encode()):
        return JSONResponse(status_code=403, content={"detail": "Forbidden."})
    return await call_next(request)


def checked_user(request: Request, user: User = Depends(current_user)) -> User:
    """The signed-in person, refused anything that changes their account while an admin has frozen it (looking is fine)."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and not is_admin(user):
        limits.change(user.sub)  # first, so a flood is turned away before it reaches the ledger
        profile = ledger.get_item(f"USER#{user.sub}", "PROFILE") or {}
        if profile.get("frozen"):
            raise HTTPException(status_code=423, detail="Your account is on hold, so money can't move right now. "
                                "Please contact Lyrpay support.")
    return user


@app.exception_handler(kyc.KycError)
def kyc_error(_: Request, error: kyc.KycError):
    return JSONResponse(status_code=error.status, content={"detail": str(error)})


@app.exception_handler(admin_ops.NotFound)
def not_found(_: Request, error: Exception):
    return JSONResponse(status_code=404, content={"detail": str(error)})


@app.exception_handler(ValueError)
def value_error(_: Request, error: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(error)})


@app.exception_handler(merchants.MerchantError)
def merchant_error(_: Request, error: merchants.MerchantError):
    return JSONResponse(status_code=error.status, content={"detail": str(error)})


@app.exception_handler(cards.CardError)
def card_error(_: Request, error: cards.CardError):
    return JSONResponse(status_code=400, content={"detail": str(error)})


@app.exception_handler(rewards.Conflict)
def conflict(_: Request, error: rewards.Conflict):
    return JSONResponse(status_code=409, content={"detail": str(error)})


def currency_code(raw: str) -> str:
    code = (raw or "").upper()
    if not CURRENCY.match(code):
        raise ValueError("Choose a currency.")
    return code


def money(amount: Decimal, currency: str) -> str:
    return str(quantize(amount, currency))


# What a payment provider calls a withdrawal or top-up (Stripe transfer, Wise or Plaid transfer, Checkout session) and
# which provider carried it: for the super admin only. Everyone else sees whether it has been handed to the bank.
ADMIN_ONLY = ("reference", "rail", "attempt", "recipient", "source")


def public_line(tx: dict, admin: bool = False) -> dict:
    line = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in tx.items() if k not in ledger.INTERNAL}
    if tx.get("kind") == "withdraw" and tx.get("reference"):
        line["sent"] = True
    if not admin:
        for key in ADMIN_ONLY:
            line.pop(key, None)
    return line


def statement(sub: str, admin: bool = False) -> dict:
    return {
        "balances": {c: money(a, c) for c, a in sorted(ledger.balances(sub).items())},
        "transactions": [public_line(tx, admin) for tx in ledger.transactions(sub)],
    }


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "lyrpay"}


@app.get("/api/config")
def config():
    return {"cardPayments": bool(stripe_client.secret_key()), "paypal": paypal_client.env() == "live",
            "wise": wise_client.env() == "live", "fxFeeBps": int(FX_FEE_BPS), "topupLeastUsd": str(TOPUP_LEAST_USD)}


def visitor_ip(request: Request) -> str:
    # CloudFront sets CloudFront-Viewer-Address ("ip:port") itself; viewers can't spoof it
    viewer = request.headers.get("cloudfront-viewer-address", "")
    if viewer:
        return viewer.rsplit(":", 1)[0]
    return request.client.host if request.client else "unknown"


@app.post("/api/lyrbot")
async def lyrbot_chat(request: Request):
    """Lyrbot, the site's help assistant: open to every visitor, capped per visitor per hour and site-wide per day."""
    try:
        if not lyrbot.enabled():
            return JSONResponse(status_code=503, content={"error": lyrbot.FALLBACK_REPLY})
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
        conversation = lyrbot.clean_messages(body.get("messages") if isinstance(body, dict) else None)
        if not conversation:
            return JSONResponse(status_code=422, content={"error": "Type a question for Lyrbot."})
        limited = lyrbot.limit_message(visitor_ip(request))
        if limited:
            return JSONResponse(status_code=429, content={"error": limited})
        status, answer = await run_in_threadpool(lyrbot.reply, conversation)
        return JSONResponse(status_code=status, content=answer)
    except Exception:
        logger.exception("Lyrbot failed")
        return JSONResponse(status_code=500, content={"error": lyrbot.FALLBACK_REPLY})


PHONE_AUTH_URL = os.getenv("PHONE_AUTH_URL", "https://73j9469lxd.execute-api.us-east-1.amazonaws.com").rstrip("/")


@app.post("/api/auth/phone/{action}")
async def phone_auth(action: str, request: Request):
    """Mobile sign-up and password resets for the shared Lyr account pool: Lyrtrip's API texts and checks
    the code (Twilio Verify) and creates the account. Relayed here because that API only takes Lyrtrip's origins."""
    if action not in ("send", "register", "reset"):
        raise HTTPException(status_code=400, detail="Unknown request.")
    # Open to anyone and it sends texts: capped per visitor and per day (limits.py)
    await run_in_threadpool(limits.signup, action, visitor_ip(request))
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"{PHONE_AUTH_URL}/api/auth/phone/{action}",
            content=await request.body(), headers={"content-type": "application/json"},
        )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=body.get("error") or "Mobile sign-in is unavailable right now.")
    return {"success": True}


@app.get("/api/me")
def me(user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    settle_withdrawals(user.sub, profile)
    settle_topups(user.sub)
    try:
        mail.welcome(profile)
    except Exception:
        logger.exception("Welcome email for %s failed", user.sub)
    return {
        "profile": {k: profile.get(k, "") for k in ("name", "email", "phone", "currency", "country")},
        "admin": is_admin(user),
        "business": rewards.public_business(profile.get("business")),
        "kyc": kyc.public(profile.get("kyc")),
        "frozen": bool(profile.get("frozen")),
        **statement(user.sub, is_admin(user)),
    }


# ── Verification (KYC): a carrier-checked mobile number ──────────────────────

@app.get("/api/kyc")
def my_kyc(user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    return {"kyc": kyc.public(profile.get("kyc")), "withdrawLevel": int(rewards.settings()["kycWithdrawLevel"])}


class KycPhone(BaseModel):
    phone: str


@app.post("/api/kyc/phone")
def kyc_phone_start(body: KycPhone, user: User = Depends(checked_user)):
    ledger.ensure_profile(user)
    phone = re.sub(r"[\s().-]", "", body.phone or "")
    if not PHONE.match(phone):
        raise ValueError("Enter your mobile number with the country code, like +91 98765 43210.")
    limits.kyc_text(user.sub)
    return kyc.start_phone(user.sub, phone)


class KycCode(BaseModel):
    code: str


@app.post("/api/kyc/phone/check")
def kyc_phone_check(body: KycCode, user: User = Depends(checked_user)):
    return {"kyc": kyc.public(kyc.check_phone(user.sub, body.code.strip()))}


def require_kyc(profile: dict):
    """Withdrawals wait for a verified mobile number when the admin asks for it (Settings); 0 asks nothing."""
    needed = int(rewards.settings()["kycWithdrawLevel"])
    if kyc.level(profile.get("kyc")) < needed:
        raise HTTPException(status_code=403, detail="Verify your mobile number first: open Verify in your wallet.")


def is_admin(user: User) -> bool:
    # user.email is only set when the email is verified, so nobody can claim an admin address
    return bool(user.email) and user.email in ADMIN_EMAILS


def admin_user(user: User = Depends(checked_user)) -> User:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Only Lyrpay admins can see this.")
    return user


SECOND_HALF = ("receive", "redeem", "refund")


@app.get("/api/admin/overview")
def admin_overview(days: int = 14, _: User = Depends(admin_user)):
    """Everyone's accounts, money held and activity, valued in US dollars at today's rates."""
    days = max(1, min(days, 90))
    usd = rates.usd_rates()["rates"]

    def in_usd(amount, currency: str) -> float:
        return float(Decimal(str(amount)) / Decimal(str(usd[currency]))) if currency in usd else 0.0

    data = ledger.everything()
    names = {p["pk"]: p.get("name") or p.get("email") or p.get("phone") or "" for p in data["profiles"]}

    held: dict[str, Decimal] = {}
    held_by_user: dict[str, float] = {}
    for item in data["balances"]:
        currency, amount = item["currency"], item["amount"]
        if amount:
            held[currency] = held.get(currency, Decimal(0)) + amount
            held_by_user[item["pk"]] = held_by_user.get(item["pk"], 0.0) + in_usd(amount, currency)

    today = datetime.now(timezone.utc).date()
    daily = {(today - timedelta(days=i)).isoformat(): {"signups": 0, "volumeUsd": 0.0, "count": 0} for i in range(days)}
    by_kind: dict[str, dict] = {}
    pending = 0
    for tx in data["transactions"]:
        kind, value = tx["kind"], abs(in_usd(tx["amount"], tx["currency"]))
        bucket = by_kind.setdefault(kind, {"count": 0, "volumeUsd": 0.0})
        bucket["count"] += 1
        bucket["volumeUsd"] += value
        day = daily.get(tx["at"][:10])
        # A transfer is two lines (send and receive), and a gift card is bought then redeemed; count the money once
        if day and kind not in SECOND_HALF:
            day["count"] += 1
            day["volumeUsd"] += value
        pending += tx.get("status") == "pending"
    for profile in data["profiles"]:
        day = daily.get(str(profile.get("created", ""))[:10])
        if day:
            day["signups"] += 1

    recent = sorted(data["transactions"], key=lambda tx: tx["at"], reverse=True)[:30]
    users = sorted(data["profiles"], key=lambda p: str(p.get("created", "")), reverse=True)
    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "totals": {
            "users": len(users),
            "newUsers": sum(d["signups"] for d in daily.values()),
            "heldUsd": round(sum(in_usd(a, c) for c, a in held.items()), 2),
            "transactions": len(data["transactions"]),
            "volumeUsd": round(sum(b["volumeUsd"] for k, b in by_kind.items() if k not in SECOND_HALF), 2),
            "pendingWithdrawals": pending,
            "unsubscribed": len(data["optouts"]),
            "giftCardsOutstandingUsd": round(sum(in_usd(g["amount"], g["currency"]) for g in data["gifts"] if g.get("status") == "active"), 2),
            "giftCardsSold": len(data["gifts"]),
            "activeCoupons": sum(1 for c in data["coupons"] if c.get("active")),
            "referrals": sum(1 for p in data["profiles"] if p.get("referredBy")),
            "businesses": sum(1 for p in data["profiles"] if rewards.is_business(p)),
            "businessApplications": sum(1 for p in data["profiles"] if (p.get("business") or {}).get("status") == "pending"),
            "cardsIssued": sum(1 for c in data["cards"] if c.get("status") != "canceled"),
            "cardWaitlist": sum(1 for p in data["profiles"] if p.get("cardWaitlist")),
        },
        "held": sorted(
            ({"currency": c, "amount": money(a, c), "usd": round(in_usd(a, c), 2)} for c, a in held.items()),
            key=lambda h: h["usd"], reverse=True,
        ),
        "byKind": {k: {"count": b["count"], "volumeUsd": round(b["volumeUsd"], 2)} for k, b in by_kind.items()},
        "daily": [{"date": d, **v, "volumeUsd": round(v["volumeUsd"], 2)} for d, v in sorted(daily.items())],
        "users": [
            {
                "sub": p["pk"].removeprefix("USER#"), "frozen": bool(p.get("frozen")),
                "kyc": (p.get("kyc") or {}).get("status", "") if isinstance(p.get("kyc"), dict) else "",
                "name": p.get("name", ""), "email": p.get("email", ""), "phone": p.get("phone", ""),
                "country": p.get("country", ""), "currency": p.get("currency", ""), "created": p.get("created", ""),
                "heldUsd": round(held_by_user.get(p["pk"], 0.0), 2), "payouts": bool(p.get("payoutAccount") or p.get("bank")),
                "business": (p.get("business") or {}).get("status", ""), "referred": bool(p.get("referredBy")),
            }
            for p in users
        ],
        "recent": [
            {
                "id": tx["id"], "at": tx["at"], "kind": tx["kind"], "currency": tx["currency"], "amount": str(tx["amount"]),
                "status": tx.get("status", ""), "user": names.get(tx["pk"], ""), "counterparty": tx.get("counterparty", ""),
            }
            for tx in recent
        ],
    }


class ProfileUpdate(BaseModel):
    currency: str | None = None
    country: str | None = None


@app.patch("/api/me")
def update_me(body: ProfileUpdate, user: User = Depends(checked_user)):
    country = body.country.upper() if body.country else None
    if country and not re.match(r"^[A-Z]{2}$", country):
        raise ValueError("Choose a country.")
    profile = ledger.update_profile(
        user.sub, currency=currency_code(body.currency) if body.currency else None, country=country,
    )
    return {"profile": {k: profile.get(k, "") for k in ("name", "email", "phone", "currency", "country")}}


UNSUBSCRIBED_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Unsubscribed · Lyrpay</title></head><body style="margin:0;background:#f5f6fb;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif">
<div style="max-width:480px;margin:48px auto;padding:28px;background:#fff;border-radius:14px;color:#1f2937">
<a href="/" style="color:#5b5bf6;font-size:24px;font-weight:800;text-decoration:none">Lyrpay</a>
<h1 style="font-size:20px">{heading}</h1><p style="line-height:1.55">{body}</p></div></body></html>"""


@app.api_route("/api/unsubscribe", methods=["GET", "POST"], response_class=HTMLResponse)
def unsubscribe(t: str = ""):
    """The link in every Lyrpay email; POST is the one-click unsubscribe mail apps send."""
    email = mail.read_unsubscribe_token(t)
    if not email:
        return HTMLResponse(UNSUBSCRIBED_PAGE.format(
            heading="That link isn't valid", body="Reply to any Lyrpay email and we'll take you off the list."), 400)
    ledger.opt_out(email)
    return UNSUBSCRIBED_PAGE.format(
        heading="You're unsubscribed", body="Lyrpay won't email you any more.")


@app.get("/api/rates")
def fx_rates(base: str = "USD"):
    base = currency_code(base)
    data = rates.usd_rates()
    if base not in data["rates"]:
        raise ValueError(f"{base} isn't supported yet.")
    pivot = Decimal(str(data["rates"][base]))
    return {
        "base": base, "updated": data["updated"],
        "rates": {c: float(Decimal(str(r)) / pivot) for c, r in data["rates"].items()},
    }


@app.get("/api/crypto/markets")
def crypto(vs: str = "usd"):
    return {"vs": vs.upper(), "coins": rates.crypto_markets(vs)}


@app.get("/api/stocks/markets")
def stock_markets(group: str = "ai"):
    """Live quotes for AI shares, ETFs, world indices, popular stocks or commodities."""
    return {"group": group, "quotes": stocks.markets(group)}


# ── The Lyrpay Stripe App (stripe-app/) ──────────────────────────────────────

class StripeAppRequest(BaseModel):
    user_id: str
    account_id: str
    payment: str = ""


def stripe_app_caller(request: Request, body: StripeAppRequest):
    if not stripe_app.verified(request.headers.get("stripe-signature", ""), body.user_id, body.account_id):
        raise HTTPException(status_code=401, detail="This request isn't signed by the Lyrpay Stripe App.")
    if body.account_id != stripe_call(stripe_client.platform)["id"]:
        raise HTTPException(status_code=403, detail="The Lyrpay app only works on Lyrpay's own Stripe account.")


@app.post("/api/stripe-app/overview")
def stripe_app_overview(request: Request, body: StripeAppRequest):
    """Lyrpay's totals for the app's Dashboard drawer."""
    stripe_app_caller(request, body)
    data = admin_overview(days=30, _=None)
    return {"updated": data["updated"], "totals": data["totals"], "recent": data["recent"][:8]}


@app.post("/api/stripe-app/payment")
def stripe_app_payment(request: Request, body: StripeAppRequest):
    """For a payment in the Dashboard: whether it's a Lyrpay top-up, whose, and whether it was credited."""
    stripe_app_caller(request, body)
    if not body.payment.startswith("pi_"):
        return {"lyrpay": False}
    session = stripe_call(stripe_client.checkout_for_payment, body.payment)
    metadata = (session or {}).get("metadata") or {}
    if metadata.get("purpose") != "lyrpay_topup" or not metadata.get("user"):
        return {"lyrpay": False}
    sub = metadata["user"]
    profile = ledger.get_item(f"USER#{sub}", "PROFILE") or {}
    credited = bool(ledger.get_item(f"TOPUP#{session['id']}", "TOPUP"))
    waiting = bool(ledger.get_item(f"TOPUP#{session['id']}", "PENDING"))
    return {
        "lyrpay": True,
        "session": session["id"],
        "status": "credited" if credited else "pending" if waiting else "not credited",
        "coupon": metadata.get("coupon", ""),
        "user": {k: profile.get(k, "") for k in ("name", "email", "phone", "country", "currency", "created")},
        **statement(sub),
    }


class TopUp(BaseModel):
    amount: str
    currency: str
    coupon: str = ""
    method: str = "stripe"  # or "paypal", or "dlocal" (local ways to pay in Latin America, Africa and Asia)
    payWith: str = ""  # with Stripe: the local method chosen (a stripe_local:<type> route), e.g. alipay, wechat_pay, upi


# The least a person can add at a time: Lyrpay pays Stripe's fixed fee, which eats into a small card payment.
# Not for paying a shop (checkout_topup adds only what's missing) or for bank transfers through Wise
TOPUP_LEAST_USD = max(Decimal(os.getenv("TOPUP_LEAST_USD", "10")), MIN_TOPUP_USD)


def topup_order(body, user: User) -> tuple[str, Decimal, str]:
    """The currency, amount and promo code of a top-up, checked."""
    currency = currency_code(body.currency)
    amount = parse_amount(body.amount, currency)
    least = (TOPUP_LEAST_USD * rates.rate("USD", currency)).quantize(Decimal(1).scaleb(-exponent(currency)), rounding=ROUND_UP)
    if amount < least:
        raise ValueError(f"Add at least {money_text(least, currency)}.")
    coupon = ""
    if body.coupon.strip():
        coupon = rewards.coupon_bonus(body.coupon, user.sub, currency, amount)[0]["code"]
    return currency, amount, coupon


@app.post("/api/topup")
def topup(body: TopUp, request: Request, user: User = Depends(checked_user)):
    currency, amount, coupon = topup_order(body, user)
    if body.method == "paypal":
        if not paypal_topups(user.email):
            raise ValueError("PayPal isn't switched on yet. Pay by card instead.")
        return start_paypal(user, amount, currency, site_origin(request), coupon)
    if body.method == "dlocal":
        if not dlocal_topups(user.email):
            raise ValueError("Local payments aren't switched on yet. Pay by card instead.")
        return start_dlocal(user, amount, currency, site_origin(request), coupon)
    pay_with = local_method(body.payWith, currency, amount)
    session = start_checkout(user, amount, currency, site_origin(request), coupon, pay_with=pay_with)
    # The mobile app confirms the session itself: Checkout returns to the website, where it may not be signed in
    return {"url": session["url"], "sessionId": session["id"]}


def local_method(kind: str, currency: str, amount: Decimal) -> str:
    """The local method to open Checkout with, when the person chose one and its currency is known; "" lets Checkout
    pick from everything switched on. Checked against the Dashboard, and against the method's limit."""
    kind = kind.strip()
    if kind not in topup_methods.LOCAL:
        return ""
    label = topup_methods.LOCAL[kind][0]
    known = topup_methods.enabled()
    if known is not None and kind not in known:
        raise ValueError(f"{label} isn't switched on right now. Choose another way to pay.")
    charge = topup_methods.charged_in(kind, currency)
    if not charge:
        return ""
    most = topup_methods.MAXIMUM.get(kind)
    if most is not None and converted_charge(amount, currency, charge) > most:
        raise ValueError(f"{label} takes at most {money_text(most, charge)} at a time.")
    return kind


def converted_charge(amount: Decimal, currency: str, charge: str) -> Decimal:
    """What a top-up in `currency` costs in `charge`, at the mid-market rate, rounded up to its smallest unit."""
    if charge == currency:
        return amount
    return (amount * rates.rate(currency, charge)).quantize(Decimal(1).scaleb(-exponent(charge)), rounding=ROUND_UP)


def usd_charge(amount: Decimal, currency: str) -> Decimal:
    """What a top-up in a currency Stripe can't charge costs in US dollars, at the mid-market rate, rounded up to a cent."""
    return (amount * rates.rate(currency, "USD")).quantize(Decimal("0.01"), rounding=ROUND_UP)


def payment_customer(user: User) -> str:
    """The person's Stripe customer, which holds their saved cards; made the first time it's needed."""
    profile = ledger.ensure_profile(user)
    customer = profile.get("stripeCustomer") or ""
    if not customer:
        customer = stripe_client.create_customer(user.sub, user.email)
        ledger.update_profile(user.sub, stripeCustomer=customer)
    return customer


# The cards a person pays with (not to be confused with /api/cards, the Lyrpay Visa card)

def bank_links(profile: dict) -> bool:
    """Whether a US bank can be linked to add money from: only for people in the US, once Stripe has it switched on."""
    return (profile.get("country") or "").upper() == "US" and "us_bank_account" in (topup_methods.enabled() or set())


def saved_methods(profile: dict) -> dict:
    customer = profile.get("stripeCustomer")
    linkable = bank_links(profile)
    return {
        "cards": stripe_call(stripe_client.saved_cards, customer) if customer else [],
        "banks": stripe_call(stripe_client.saved_banks, customer) if customer and linkable else [],
        "canLinkBank": linkable, "publishableKey": cards.PUBLISHABLE_KEY, "oneTapMaxUsd": str(ONE_TAP_MAX_USD),
    }


@app.get("/api/payment-cards")
def payment_cards(user: User = Depends(checked_user)):
    return saved_methods(ledger.ensure_profile(user))


class NewMethod(BaseModel):
    kind: str = "card"  # or "bank": a US bank account
    embedded: bool = False  # shown inside Lyrpay rather than on Stripe's page


@app.post("/api/payment-cards")
def add_payment_card(request: Request, body: NewMethod | None = None, user: User = Depends(checked_user)):
    """Save a card or link a US bank with Stripe; nothing is charged."""
    body = body or NewMethod()
    if body.kind == "bank" and not bank_links(ledger.ensure_profile(user)):
        raise HTTPException(status_code=409, detail="Linking a bank to add money isn't available for you yet.")
    customer = stripe_call(payment_customer, user)
    return stripe_call(stripe_client.method_setup, customer, user.sub, site_origin(request),
                       "us_bank_account" if body.kind == "bank" else "card", body.embedded)


@app.post("/api/payment-cards/{card_id}/remove")
def remove_payment_card(card_id: str, user: User = Depends(checked_user)):
    found = saved_methods(ledger.ensure_profile(user))
    # Only a card or bank on this person's own customer can be removed
    if card_id not in [m["id"] for m in found["cards"] + found["banks"]]:
        raise HTTPException(status_code=404, detail="That isn't saved on your account.")
    stripe_call(stripe_client.forget_card, card_id)
    return {**found, **{k: [m for m in found[k] if m["id"] != card_id] for k in ("cards", "banks")}}


# One-tap top-ups are kept small, since a stolen sign-in could use them without the card in hand. Past the limits, or
# with ONE_TAP_MAX_USD=0 to switch it off, the person pays on Stripe's page as before
ONE_TAP_MAX_USD = Decimal(os.getenv("ONE_TAP_MAX_USD", "100"))
ONE_TAP_DAY_USD = Decimal(os.getenv("ONE_TAP_DAY_USD", "200"))
CHARGE_ABANDONED = 3600  # seconds to finish the bank's security check


class SavedTopUp(BaseModel):
    amount: str
    currency: str
    methodId: str
    key: str  # one per tap: sending the same one again never charges again
    coupon: str = ""


@app.post("/api/topup/saved")
def topup_saved(body: SavedTopUp, request: Request, user: User = Depends(checked_user)):
    """Add money from a saved card or linked bank in one tap. The answer's status: 'paid' (on the balance), 'pending' (a
    bank payment on its way), 'action' (the bank wants to check it's them, at url), 'checking' (no answer yet; Lyrpay
    finds out by itself) or 'checkout' (over the one-tap limit: pay on Stripe's page)."""
    currency, amount, coupon = topup_order(body, user)
    if not re.match(r"^[A-Za-z0-9-]{16,64}$", body.key):
        raise ValueError("Please try again.")
    profile = ledger.ensure_profile(user)
    found = saved_methods(profile)
    kind = next((k for k, group in (("card", "cards"), ("us_bank_account", "banks"))
                 if body.methodId in [m["id"] for m in found[group]]), "")
    if not kind:
        raise HTTPException(status_code=404, detail="That isn't saved on your account.")
    usd = rewards.usd_value(amount, currency).quantize(Decimal("0.01"), rounding=ROUND_UP)
    if usd > ONE_TAP_MAX_USD or not ledger.reserve_one_tap(user.sub, usd, ONE_TAP_DAY_USD):
        return {"status": "checkout"}
    charge = currency if kind == "card" and stripe_client.chargeable(currency) else "USD"
    intent = stripe_call(
        stripe_client.create_saved_payment, customer=profile["stripeCustomer"], method=body.methodId, kind=kind,
        user_sub=user.sub, amount=converted_charge(amount, currency, charge), currency=charge, credit=(currency, amount),
        coupon=coupon, key=body.key)
    ledger.open_charge(intent["id"], user.sub)
    refused = ""
    try:
        intent = stripe_client.confirm_saved_payment(intent["id"], f"{site_origin(request)}/?topup={intent['id']}")
    except stripe_client.StripeError as error:
        refused = str(error) if error.definitive else ""
        try:
            # What Stripe says about the payment itself decides: a repeated tap is refused though the first one was paid
            intent = stripe_client.get_payment_intent(intent["id"])
        except stripe_client.StripeError:
            return {"status": "checking", **statement(user.sub, is_admin(user))}
    return charge_answer(user, intent, refused)


def charge_answer(user: User, intent: dict, refused: str = "") -> dict:
    status, credited = settle_charge(user.sub, intent)
    if status == "failed":
        raise HTTPException(status_code=402, detail=refused or "The payment didn't go through. Nothing was added.")
    url = ((intent.get("next_action") or {}).get("redirect_to_url") or {}).get("url", "")
    if status == "action" and not url:
        # Stripe wants a check that can't be done from here: give this one up and use its page instead
        try:
            stripe_client.cancel_payment(intent["id"])
            ledger.close_charge(intent["id"], "failed")
        except stripe_client.StripeError as error:
            logger.warning("One-tap payment %s couldn't be cancelled: %s", intent["id"], error)
            status = "checking"
        else:
            return {"status": "checkout"}
    return {"status": status, "url": url, **credited, **statement(user.sub, is_admin(user))}


def settle_charge(sub: str, intent: dict) -> tuple[str, dict]:
    """Record where a one-tap payment has got to: 'paid' (credited, once), 'pending', 'failed', 'action' or 'checking'."""
    meta, ref = intent.get("metadata") or {}, intent["id"]
    if meta.get("purpose") != stripe_client.ONE_TAP or meta.get("user") != sub:
        raise HTTPException(status_code=409, detail="That payment belongs to another account.")
    currency, amount = meta["credit_currency"], Decimal(meta["credit_amount"])
    details = {"currency": currency, "amount": money(amount, currency), "bonus": money(Decimal(0), currency), "couponNote": ""}
    if intent["status"] == "succeeded":
        done = credit_payment(sub, ref, currency, amount, meta.get("coupon", ""), "Stripe")
        ledger.close_charge(ref, "paid")
        return "paid", done
    if intent["status"] == "processing":
        # A bank payment takes days: a pending line, credited by check_topup once the money is in
        ledger.start_topup(sub, ref, currency, amount)
        ledger.close_charge(ref, "processing")
        return "pending", details
    if intent["status"] in ("requires_payment_method", "canceled"):
        ledger.close_charge(ref, "failed")
        return "failed", details
    return ("action" if intent["status"] == "requires_action" else "checking"), details


def sweep_charge(charge: dict) -> str:
    """A one-tap payment nobody came back from: settle it, or cancel one left unfinished for an hour."""
    ref = charge["pk"].removeprefix("CHARGE#")
    try:
        status = settle_charge(charge["sub"], stripe_client.get_payment_intent(ref))[0]
        if status in ("action", "checking") and (
                datetime.now(timezone.utc) - datetime.fromisoformat(charge["at"])).total_seconds() > CHARGE_ABANDONED:
            status = settle_charge(charge["sub"], stripe_client.cancel_payment(ref))[0]
    except stripe_client.StripeError as error:
        logger.warning("Checking one-tap payment %s: %s", ref, error)
        return "pending"
    return status if status in ("paid", "failed") else "pending"


def sweep_charges() -> dict:
    return sweep("charge", sweep_charge)


def start_checkout(user: User, amount: Decimal, currency: str, origin: str, coupon: str, return_path: str = "/",
                   pay_with: str = "") -> dict:
    """A Stripe Checkout session for a top-up. In a currency Stripe can't charge, the person pays the US dollar
    equivalent and the wallet still gets the amount in their currency. pay_with: a local method from local_method(),
    charged in a currency it takes (UPI in rupees, Alipay and WeChat Pay in yuan or US dollars) at the mid-market rate."""
    common = {"user_sub": user.sub, "email": user.email, "origin": origin, "coupon": coupon, "return_path": return_path}
    if pay_with:
        charge = topup_methods.charged_in(pay_with, currency)
        if charge == currency:
            return stripe_call(stripe_client.create_checkout, amount=amount, currency=currency, pay_with=pay_with, **common)
        return stripe_call(stripe_client.create_checkout, amount=converted_charge(amount, currency, charge), currency=charge,
                           credit=(currency, amount), pay_with=pay_with, **common)
    # Saved cards are a convenience: without a customer Checkout just asks for the card
    try:
        customer = payment_customer(user)
    except stripe_client.StripeError as error:
        logger.warning("No Stripe customer for %s: %s", user.sub, error)
        customer = ""
    if customer:
        common["customer"] = customer
    if stripe_client.chargeable(currency):
        try:
            return stripe_client.create_checkout(amount=amount, currency=currency, **common)
        except stripe_client.StripeError as error:
            if not (error.definitive and stripe_client.INVALID_CURRENCY.search(str(error))):
                raise HTTPException(status_code=502, detail=str(error))
            stripe_client.UNCHARGEABLE.add(currency)
    return stripe_call(
        stripe_client.create_checkout, amount=usd_charge(amount, currency), currency="USD", credit=(currency, amount), **common,
    )


def paypal_topups(email: str) -> bool:
    """PayPal top-ups once its keys are set. Sandbox keys only for admins, whose test payments credit pretend money:
    nobody else's wallet ever gets a sandbox payment."""
    current = paypal_client.env()
    return current == "live" or (current == "sandbox" and bool(email) and email in ADMIN_EMAILS)


def paypal_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except paypal_client.PayPalError as error:
        raise HTTPException(status_code=502, detail=str(error))


PAYPAL_REF = re.compile(r"^paypal_([A-Z0-9]{8,36})$")


def start_paypal(user: User, amount: Decimal, currency: str, origin: str, coupon: str) -> dict:
    """A PayPal order for a top-up. In a currency PayPal can't charge, the person pays the US dollar equivalent and
    the wallet still gets the amount in their currency. The order is recorded so the payment is credited as recorded,
    whatever comes back in the browser."""
    charge_currency, charge = (currency, amount) if paypal_client.payable(currency, amount) else ("USD", usd_charge(amount, currency))
    reference = f"{user.sub}-{int(time.time() * 1000)}"
    description = f"Lyrpay balance top-up: {amount} {currency}"
    order = paypal_call(paypal_client.create_order, reference=reference, amount=charge, currency=charge_currency,
                        description=description, origin=origin)
    ledger.save_paypal_order(order["id"], sub=user.sub, currency=currency, amount=amount, chargeCurrency=charge_currency,
                             charge=paypal_client.value(charge, charge_currency), coupon=coupon, env=paypal_client.env())
    return {"url": order["url"], "sessionId": f"paypal_{order['id']}"}


def paypal_order(ref: str) -> tuple[str, dict]:
    """The order id and Lyrpay's record of a PayPal top-up reference (paypal_<order id>)."""
    match = PAYPAL_REF.match(ref)
    record = ledger.get_item(f"PAYPAL#{match.group(1)}", "ORDER") if match else None
    if not record:
        raise ValueError("That payment link isn't valid.")
    return match.group(1), record


def paypal_capture_matches(capture: dict, record: dict) -> bool:
    paid = capture.get("amount") or {}
    return paid.get("currency_code") == record["chargeCurrency"] and Decimal(paid.get("value", "0")) == Decimal(record["charge"])


def settle_paypal(sub: str, ref: str, order_id: str, record: dict, capture: dict) -> str:
    """Record a PayPal capture: 'paid' (credited), 'pending' (PayPal is holding it) or 'failed'."""
    status = capture.get("status")
    if status in ("DECLINED", "FAILED"):
        waiting = ledger.get_item(f"TOPUP#{ref}", "PENDING")
        if waiting:
            line = ledger.get_item(f"USER#{sub}", waiting["tx"])
            if line:
                ledger.fail_topup(line)
        return "failed"
    if not paypal_capture_matches(capture, record):
        logger.error("PayPal order %s captured %s, expected %s %s: not credited", order_id, capture.get("amount"),
                     record["charge"], record["chargeCurrency"])
        raise HTTPException(status_code=409, detail="That PayPal payment doesn't match the top-up. Contact support.")
    if status == "COMPLETED":
        return "paid"
    if capture.get("id") and not record.get("capture"):
        ledger.note_paypal_capture(order_id, capture["id"])
    ledger.start_topup(sub, ref, record["currency"], Decimal(record["amount"]), counterparty="PayPal")
    return "pending"


def confirm_paypal(user: User, ref: str) -> dict:
    order_id, record = paypal_order(ref)
    if record["sub"] != user.sub:
        raise HTTPException(status_code=409, detail="That payment belongs to another account.")
    if record.get("env") != paypal_client.env():
        raise HTTPException(status_code=409, detail="That PayPal payment was made in test mode.")
    currency, amount = record["currency"], Decimal(record["amount"])
    if ledger.get_item(f"TOPUP#{ref}", "TOPUP"):  # credited already: say so without asking PayPal
        return {"credited": False, "currency": currency, "amount": money(amount, currency), "bonus": money(Decimal(0), currency),
                "couponNote": "", **statement(user.sub, is_admin(user))}
    order = paypal_call(paypal_client.get_order, order_id)
    if order.get("status") == "APPROVED":
        try:
            order = paypal_client.capture(order_id)
        except paypal_client.PayPalError as error:
            if error.issue == "ORDER_ALREADY_CAPTURED":
                order = paypal_call(paypal_client.get_order, order_id)
            elif error.definitive:
                # INSTRUMENT_DECLINED and the like: nothing was taken; the person can try again with another way to pay
                raise HTTPException(status_code=409, detail=f"PayPal didn't take the payment: {error}")
            else:
                raise HTTPException(status_code=502, detail=str(error))
    capture = paypal_client.first_capture(order) if order.get("status") == "COMPLETED" else None
    if not capture:
        raise HTTPException(status_code=409, detail="That payment hasn't completed yet.")
    outcome = settle_paypal(user.sub, ref, order_id, record, capture)
    if outcome == "failed":
        raise HTTPException(status_code=409, detail="PayPal declined the payment. Nothing was added.")
    if outcome == "pending":
        return {"credited": False, "pending": True, "currency": currency, "amount": money(amount, currency),
                "bonus": money(Decimal(0), currency), "couponNote": "", **statement(user.sub, is_admin(user))}
    return {**credit_payment(user.sub, ref, currency, amount, record.get("coupon", ""), "PayPal"), **statement(user.sub, is_admin(user))}


def dlocal_topups(email: str) -> bool:
    """dLocal top-ups once its keys are set: live keys for everyone unless admins_only, sandbox keys for admins only
    (their test payments credit pretend money)."""
    current = dlocal_client.env()
    admin = bool(email) and email in ADMIN_EMAILS
    return admin if current == "sandbox" or (current == "live" and dlocal_client.admins_only()) else current == "live"


def dlocal_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except dlocal_client.DLocalError as error:
        raise HTTPException(status_code=400 if error.definitive else 502, detail=str(error))


DLOCAL_REF = re.compile(r"^dlocal_([0-9a-f]{24})$")


def start_dlocal(user: User, amount: Decimal, currency: str, origin: str, coupon: str) -> dict:
    """A dLocal Go payment for a top-up, in the person's currency when dLocal charges in it, else the US dollar
    equivalent (dLocal shows the local amount at checkout). Recorded so it's credited as recorded."""
    charge_currency, charge = (currency, amount) if currency in dlocal_client.currencies() else ("USD", usd_charge(amount, currency))
    charge = charge.quantize(Decimal("0.01"), rounding=ROUND_UP)
    ref = f"dlocal_{secrets.token_hex(12)}"
    site = os.getenv("SITE_URL") or ALLOWED_ORIGINS[0]
    payment = dlocal_call(
        dlocal_client.create_payment, order_id=ref, amount=charge, currency=charge_currency,
        country=ledger.ensure_profile(user).get("country", ""), description=f"Lyrpay balance top-up: {amount} {currency}",
        email=user.email, success_url=f"{origin}/?topup={ref}", back_url=f"{origin}/?topup=cancelled",
        notification_url=f"{site}/api/dlocal/notify",
    )
    ledger.save_dlocal_payment(ref, payment["id"], sub=user.sub, currency=currency, amount=amount, chargeCurrency=charge_currency,
                               charge=dlocal_client.value(charge), coupon=coupon, env=dlocal_client.env())
    return {"url": payment["url"], "sessionId": ref}


def dlocal_record(ref: str) -> dict:
    record = ledger.get_item(f"DLOCAL#{ref}", "ORDER") if DLOCAL_REF.match(ref) else None
    if not record:
        raise ValueError("That payment link isn't valid.")
    return record


def settle_dlocal(sub: str, ref: str, record: dict, payment: dict) -> tuple[str, dict | None]:
    """Record what dLocal says about a payment: 'paid' (credited, with the credit's details), 'pending' (cash or bank
    payment on its way), 'open' (nothing paid yet) or 'failed'."""
    status = payment.get("status")
    if status in ("REJECTED", "CANCELLED", "EXPIRED"):
        waiting = ledger.get_item(f"TOPUP#{ref}", "PENDING")
        if waiting:
            line = ledger.get_item(f"USER#{sub}", waiting["tx"])
            if line:
                ledger.fail_topup(line)
        return "failed", None
    try:
        matches = (str(payment.get("currency", "")).upper() == record["chargeCurrency"]
                   and Decimal(str(payment.get("amount"))).quantize(Decimal("0.01")) == Decimal(record["charge"]))
    except ArithmeticError:
        matches = False
    if not matches:
        logger.error("dLocal payment %s is %s %s, expected %s %s: not credited", record["payment"], payment.get("amount"),
                     payment.get("currency"), record["charge"], record["chargeCurrency"])
        raise HTTPException(status_code=409, detail="That payment doesn't match the top-up. Contact support.")
    if status == "PAID":
        return "paid", credit_payment(sub, ref, record["currency"], Decimal(record["amount"]), record.get("coupon", ""), "dLocal")
    if payment.get("status_detail") == "PENDING_PAYMENT":
        ledger.start_topup(sub, ref, record["currency"], Decimal(record["amount"]), counterparty="dLocal")
        return "pending", None
    return "open", None


def confirm_dlocal(user: User, ref: str) -> dict:
    record = dlocal_record(ref)
    if record["sub"] != user.sub:
        raise HTTPException(status_code=409, detail="That payment belongs to another account.")
    if record.get("env") != dlocal_client.env():
        raise HTTPException(status_code=409, detail="That payment was made in test mode.")
    currency, amount = record["currency"], Decimal(record["amount"])
    nothing = {"currency": currency, "amount": money(amount, currency), "bonus": money(Decimal(0), currency), "couponNote": ""}
    if ledger.get_item(f"TOPUP#{ref}", "TOPUP"):  # credited already, maybe by dLocal's notification
        return {"credited": False, **nothing, **statement(user.sub, is_admin(user))}
    outcome, credited = settle_dlocal(user.sub, ref, record, dlocal_call(dlocal_client.get_payment, record["payment"]))
    if outcome == "paid":
        return {**credited, **statement(user.sub, is_admin(user))}
    if outcome == "failed":
        raise HTTPException(status_code=409, detail="dLocal didn't take the payment. Nothing was added.")
    if outcome == "pending":
        return {"credited": False, "pending": True, "provider": "dLocal", **nothing, **statement(user.sub, is_admin(user))}
    raise HTTPException(status_code=409, detail="That payment hasn't completed yet.")


def check_dlocal_topup(sub: str, tx: dict) -> str:
    """A cash or bank payment through dLocal: credited once dLocal has it, marked failed if it expires."""
    ref = tx["reference"]
    record = dlocal_record(ref)
    if record.get("env") != dlocal_client.env():
        return "pending"
    try:
        outcome = settle_dlocal(sub, ref, record, dlocal_client.get_payment(record["payment"]))[0]
    except dlocal_client.DLocalError as error:
        logger.warning("Checking dLocal top-up %s: %s", ref, error)
        return "pending"
    return "pending" if outcome == "open" else outcome


@app.post("/api/dlocal/notify")
async def dlocal_notify(request: Request):
    """dLocal Go posts {"payment_id"} on every status change, signed; the payment is read back from dLocal, so only
    what dLocal itself reports is credited. Anything but 200 makes dLocal retry every 10 minutes."""
    payload = await request.body()
    return await run_in_threadpool(dlocal_notification, payload, request.headers.get("authorization", ""))


def dlocal_notification(payload: bytes, authorization: str) -> dict:
    if not dlocal_client.signature_ok(payload, authorization):
        raise HTTPException(status_code=401, detail="Bad signature.")
    try:
        payment_id = str(json.loads(payload).get("payment_id") or "")
    except (ValueError, AttributeError):
        payment_id = ""
    found = ledger.get_item(f"DLOCALPAY#{payment_id}", "REF") if payment_id else None
    if not found:
        return {"received": True}  # a refund, or a payment Lyrpay didn't open
    record = dlocal_record(found["ref"])
    if record.get("env") != dlocal_client.env():
        return {"received": True}
    payment = dlocal_call(dlocal_client.get_payment, payment_id)
    try:
        outcome = settle_dlocal(record["sub"], found["ref"], record, payment)[0]
    except HTTPException as error:
        if error.status_code == 409:
            return {"received": True}  # logged; held for support, retrying won't change it
        raise
    logger.info("dLocal payment %s: %s", payment_id, outcome)
    return {"received": True}


def checkout_credit(session: dict) -> tuple[str, Decimal]:
    """The currency and amount a Checkout session puts in the wallet: what was paid, or for a payment made in US
    dollars for a currency Stripe can't charge, the amount in that currency."""
    meta = session.get("metadata") or {}
    if meta.get("credit_currency") and meta.get("credit_amount"):
        return meta["credit_currency"], Decimal(meta["credit_amount"])
    currency = session["currency"].upper()
    return currency, from_minor(session["amount_total"], currency)


@app.get("/api/coupons/check")
def coupon_check(code: str, amount: str, currency: str, user: User = Depends(checked_user)):
    """The bonus a promo code would add to this top-up."""
    currency = currency_code(currency)
    coupon, bonus = rewards.coupon_bonus(code, user.sub, currency, parse_amount(amount, currency))
    return {"code": coupon["code"], "bonus": money(bonus, currency), "currency": currency, "description": coupon.get("description", "")}


@app.get("/api/topup/methods")
def topup_methods_for_me(currency: str = "", user: User = Depends(checked_user)):
    """Ways to pay a top-up from the person's country: cards everywhere, plus the local methods Stripe has switched on.
    chargedIn is USD when Stripe can't charge in the chosen currency."""
    code = currency.upper()
    ways = topup_methods.for_country(ledger.ensure_profile(user).get("country", ""), code)
    paypal = paypal_topups(user.email)
    dlocal = dlocal_topups(user.email) and (ways["country"] in dlocal_client.COUNTRIES or user.email in ADMIN_EMAILS)
    return {
        **ways, "currency": code, "chargedIn": code if not code or stripe_client.chargeable(code) else "USD",
        # PayPal: whether it's offered, and the currency it charges this top-up in (whole HUF/JPY/TWD amounts aside)
        "paypal": paypal, "paypalTest": paypal and paypal_client.env() == "sandbox",
        "paypalChargedIn": code if not code or code in paypal_client.CURRENCIES else "USD",
        # dLocal: local ways to pay where dLocal Go collects (admins see it anywhere, to try it)
        "dlocal": dlocal, "dlocalTest": dlocal and dlocal_client.env() == "sandbox",
    }


# --- One ranked list of ways to add or withdraw money, for the person's country and currency (money_routes.py) ---

BANK_COUNTERPARTY = "Bank transfer"
COUNTERPARTY_ROUTE = {"Stripe": "card", "PayPal": "paypal", "dLocal": "dlocal", BANK_COUNTERPARTY: "wise_bank"}


def bank_topups(email: str) -> bool:
    """Adding money by bank transfer to Lyrpay's Wise account details: live Wise for everyone, sandbox for admins only."""
    return wise_payouts(email)


def used_routes(sub: str) -> set[str]:
    """The ways the person has added or withdrawn money before (and it didn't fail)."""
    used = set()
    for tx in ledger.transactions(sub, 40):
        if tx.get("status") == "failed":
            continue
        if tx.get("kind") == "topup":
            used.add(COUNTERPARTY_ROUTE.get(tx.get("counterparty", ""), ""))
        elif tx.get("kind") == "withdraw":
            used.add("wise_payout" if tx.get("rail") == "wise" else "bank_payout")
    return used - {""}


@app.get("/api/money/routes")
def money_routes_for_me(direction: str = "add", currency: str = "", amount: str = "", user: User = Depends(checked_user)):
    """Every way the person can add (direction=add) or withdraw money right now, best first, each with why."""
    profile = ledger.ensure_profile(user)
    country = (profile.get("country") or "").upper()
    home = (profile.get("currency") or "USD").upper()
    wanted = currency_code(currency) if currency else home
    usd = None
    if amount:
        try:
            usd = rewards.usd_value(parse_amount(amount, wanted), wanted)
        except (ValueError, ArithmeticError, KeyError):
            usd = None
    if direction == "withdraw":
        wise_on = wise_payouts(user.email)
        try:
            main = payouts_main(user, profile)
        except HTTPException:
            main = None
        routes = money_routes.withdraw_routes(country=country, home=home, wise_on=wise_on,
                                              wise_open=wise_on and wise_client.route_open(home),
                                              wise_source=wise_client.source(), main=main)
    else:
        dlocal = dlocal_topups(user.email) and (country in dlocal_client.COUNTRIES or user.email in ADMIN_EMAILS)
        routes = money_routes.add_routes(
            country=country, home=home, wanted=wanted,
            receivable=wise_client.receive_currencies() if bank_topups(user.email) else set(),
            stripe_ways=topup_methods.for_country(country, wanted), paypal=paypal_topups(user.email),
            paypal_currency=wanted if wanted in paypal_client.CURRENCIES else "USD", dlocal=dlocal,
            card_on=bool(stripe_client.secret_key()), card_currency=wanted if stripe_client.chargeable(wanted) else "USD",
        )
    return {
        "direction": "withdraw" if direction == "withdraw" else "add", "country": country, "home": home, "currency": wanted,
        "routes": money_routes.rank(routes, home=home, wanted=wanted, usd_amount=usd, used=used_routes(user.sub)),
    }


@app.get("/api/topup/bank")
def topup_bank(currency: str = "", user: User = Depends(checked_user)):
    """Lyrpay's bank details to send a transfer to, in a currency, and the person's own reference that credits it."""
    if not bank_topups(user.email):
        raise HTTPException(status_code=503, detail="Bank transfers aren't switched on yet. Pay by card instead.")
    details = wise_call(wise_client.account_details)
    if not details:
        raise HTTPException(status_code=503, detail="Bank transfers aren't switched on yet. Pay by card instead.")
    profile = ledger.ensure_profile(user)
    codes = {d["currency"] for d in details}
    home = (profile.get("currency") or "USD").upper()
    chosen = currency.upper() if currency.upper() in codes else money_routes.bank_in_currency(
        (profile.get("country") or "").upper(), home, home, codes)
    entry = next(d for d in details if d["currency"] == chosen)
    return {
        "currency": chosen, "currencies": sorted(codes), "reference": ledger.deposit_reference(user.sub),
        "options": entry["options"], "test": wise_client.env() == "sandbox",
    }


def wise_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def scan_bank_deposits(days: int = 3) -> dict:
    """Credit bank transfers that reached Lyrpay's Wise balances with a person's reference, each once (by Wise's own
    reference number). Ones without a known reference are kept for support, not credited."""
    outcome = {"credited": 0, "unmatched": 0, "subs": []}
    current = wise_client.env()
    if not current:
        return outcome
    now = datetime.now(timezone.utc)
    since, until = wise_time(now - timedelta(days=days)), wise_time(now)
    for balance in wise_client.balances():
        for deposit in wise_client.deposits(balance["id"], balance["currency"], since, until):
            ref = f"wisein_{deposit['id']}"
            if ledger.get_item(f"TOPUP#{ref}", "TOPUP"):
                continue
            owner = ledger.deposit_owner(deposit["reference"])
            try:
                currency = currency_code(deposit["currency"])
            except ValueError:
                owner = None
            if not owner or deposit["amount"] <= 0:
                if ledger.note_unmatched_deposit(deposit["id"], amount=str(deposit["amount"]), currency=deposit["currency"],
                                                 sender=deposit["sender"][:120], reference=deposit["reference"][:200],
                                                 depositAt=deposit["at"]):
                    logger.warning("Wise deposit %s (%s %s from %s) has no Lyrpay reference: held for support",
                                   deposit["id"], deposit["amount"], deposit["currency"], deposit["sender"])
                outcome["unmatched"] += 1
                continue
            sub = owner[0]
            if current == "sandbox":
                # Sandbox deposits are pretend money: only admins' wallets may receive them
                if (ledger.get_item(f"USER#{sub}", "PROFILE") or {}).get("email") not in ADMIN_EMAILS:
                    continue
            credited = credit_payment(sub, ref, currency, quantize(deposit["amount"], currency), "", BANK_COUNTERPARTY)
            if credited["credited"]:
                outcome["credited"] += 1
                outcome["subs"].append(sub)
                logger.info("Credited Wise deposit %s: %s %s", deposit["id"], deposit["amount"], currency)
    return outcome


def sweep_bank_deposits() -> dict:
    try:
        found = scan_bank_deposits()
    except wise_client.WiseError as error:
        logger.warning("Checking Wise deposits: %s", error)
        return {"error": str(error)}
    return {"credited": found["credited"], "unmatched": found["unmatched"]}


BANK_CHECK_GAP = 20
_bank_checked = 0.0


@app.post("/api/topup/bank/check")
def topup_bank_check(user: User = Depends(checked_user)):
    """"I've sent it": look for the person's transfer now rather than at the next sweep."""
    global _bank_checked
    if not bank_topups(user.email):
        raise HTTPException(status_code=503, detail="Bank transfers aren't switched on yet.")
    found = 0
    if time.monotonic() - _bank_checked > BANK_CHECK_GAP:
        _bank_checked = time.monotonic()
        found = wise_call(scan_bank_deposits, 2)["subs"].count(user.sub)
    return {"found": found, **statement(user.sub, is_admin(user))}


class TopUpConfirm(BaseModel):
    sessionId: str


@app.post("/api/topup/confirm")
def topup_confirm(body: TopUpConfirm, user: User = Depends(checked_user)):
    if body.sessionId.startswith("paypal_"):
        return confirm_paypal(user, body.sessionId)
    if body.sessionId.startswith("dlocal_"):
        return confirm_dlocal(user, body.sessionId)
    if re.match(r"^pi_[A-Za-z0-9_]+$", body.sessionId):  # back from the bank's check on a one-tap payment
        answer = charge_answer(user, stripe_call(stripe_client.get_payment_intent, body.sessionId))
        if answer["status"] in ("paid", "pending"):
            return {"credited": answer["status"] == "paid", **answer, "pending": answer["status"] == "pending"}
        raise HTTPException(status_code=409, detail="That payment hasn't completed yet.")
    if not re.match(r"^cs_[A-Za-z0-9_]+$", body.sessionId):
        raise ValueError("That payment link isn't valid.")
    session = stripe_call(stripe_client.get_checkout, body.sessionId)
    if session.get("client_reference_id") != user.sub:
        raise HTTPException(status_code=409, detail="That payment belongs to another account.")
    if session.get("payment_status") == "paid":
        return {**credit_checkout(user.sub, body.sessionId, session), **statement(user.sub, is_admin(user))}
    # Bank debits (ACH) finish checkout days before the money arrives; the line waits as pending until then
    if session.get("status") == "complete" and session.get("payment_status") == "unpaid":
        currency, amount = checkout_credit(session)
        ledger.start_topup(user.sub, body.sessionId, currency, amount)
        return {
            "credited": False, "pending": True, "currency": currency, "amount": money(amount, currency),
            "bonus": money(Decimal(0), currency), "couponNote": "", **statement(user.sub),
        }
    raise HTTPException(status_code=409, detail="That payment hasn't completed yet.")


def credit_checkout(sub: str, session_id: str, session: dict) -> dict:
    """Credit a paid Checkout session to the person, with its promo bonus and any referral reward, at most once."""
    currency, amount = checkout_credit(session)
    return credit_payment(sub, session_id, currency, amount, (session.get("metadata") or {}).get("coupon", ""), "Stripe")


def credit_payment(sub: str, session_id: str, currency: str, amount: Decimal, code: str, counterparty: str) -> dict:
    """Credit a paid top-up (a Checkout session or a PayPal order) with its promo bonus and any referral reward."""
    # A promo code chosen at checkout is checked again now: it may have run out since
    extras, bonus, coupon_note = [], Decimal(0), ""
    if code:
        try:
            coupon, bonus = rewards.coupon_bonus(code, sub, currency, amount)
            extras = rewards.coupon_writes(coupon, sub, session_id, currency, bonus)
        except ValueError as error:
            coupon_note = str(error)
    credited = True
    try:
        if not ledger.credit_topup(sub, session_id, currency, amount, bonus, extras, counterparty) and extras:
            bonus, coupon_note = Decimal(0), "That promo code ran out before your payment finished."
    except ledger.AlreadyApplied:
        credited, bonus, coupon_note = False, Decimal(0), ""
    # Safe to repeat: the referral bonus is paid at most once per referred person
    rewards.reward_referral(sub, currency, amount)
    return {
        "credited": credited, "currency": currency, "amount": money(amount, currency),
        "bonus": money(bonus, currency), "couponNote": coupon_note,
    }


def conversion(source: str, target: str, amount: Decimal, fee_bps: Decimal = FX_FEE_BPS) -> tuple[Decimal, Decimal]:
    try:
        mid = rates.rate(source, target)
    except KeyError as error:
        raise ValueError(str(error).strip("'\""))
    applied = mid * (1 - fee_bps / 10000)
    return applied, quantize(amount * applied, target)


def optional_user(authorization: str = Header(default="")) -> User | None:
    try:
        return current_user(authorization) if authorization else None
    except HTTPException:
        return None


def fee_for(user: User | None) -> Decimal:
    """Business accounts convert at the business fee; everyone else at FX_FEE_BPS."""
    profile = ledger.get_item(f"USER#{user.sub}", "PROFILE") if user else None
    return rewards.fee_bps(profile, FX_FEE_BPS)


@app.get("/api/convert/quote")
def convert_quote(source: str, target: str, amount: str, user: User | None = Depends(optional_user)):
    source, target = currency_code(source), currency_code(target)
    value = parse_amount(amount, source)
    fee = fee_for(user)
    applied, received = conversion(source, target, value, fee)
    return {"rate": str(applied), "receive": money(received, target), "feeBps": int(fee)}


class Convert(BaseModel):
    source: str
    target: str
    amount: str


@app.post("/api/convert")
def convert(body: Convert, user: User = Depends(checked_user)):
    source, target = currency_code(body.source), currency_code(body.target)
    if source == target:
        raise ValueError("Pick two different currencies.")
    amount = parse_amount(body.amount, source)
    fee = fee_for(user)
    applied, received = conversion(source, target, amount, fee)
    if received <= 0:
        raise ValueError("That amount is too small to convert.")
    try:
        fee_usd = rewards.usd_value(amount, source) * fee / 10000
    except KeyError:
        fee_usd = Decimal(0)
    earned = rewards.fee_reward_writes(user.sub, ledger.ensure_profile(user), fee_usd)
    try:
        ledger.convert(user.sub, source, amount, target, received, applied, earned)
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {source}.")
    return {"receive": money(received, target), **statement(user.sub, is_admin(user))}


def handle_of(raw: str) -> str:
    raw = (raw or "").strip()
    if "@" in raw:
        return raw.lower()
    phone = re.sub(r"[\s().-]", "", raw)
    if not PHONE.match(phone):
        raise ValueError("Enter their email or mobile number with the country code, like +1 415 555 2671.")
    return phone


def find_payee(raw: str, user: User) -> dict:
    """Who to pay: an email, a mobile number, or a pay code (bare, or the lyrpay.com/to/<code> link in a QR)."""
    code = pay_requests.code_in(raw)
    if code:
        sub = pay_requests.code_owner(code)
        profile = ledger.get_item(f"USER#{sub}", "PROFILE") if sub else None
        found = {"sub": sub, "name": profile.get("name", "")} if profile else None
        if not found:
            raise HTTPException(status_code=409, detail="That Lyrpay code isn't in use.")
    else:
        found = ledger.find_recipient(handle_of(raw))
        if not found:
            raise HTTPException(status_code=409, detail="No Lyrpay account uses that email or number yet.")
    if found["sub"] == user.sub:
        raise ValueError("That's you.")
    return found


@app.get("/api/recipient")
def recipient(q: str, user: User = Depends(checked_user)):
    return {"name": find_payee(q, user)["name"]}


class Transfer(BaseModel):
    to: str
    amount: str
    currency: str
    note: str = ""


@app.post("/api/transfer")
def transfer(body: Transfer, user: User = Depends(checked_user)):
    currency = currency_code(body.currency)
    amount = parse_amount(body.amount, currency)
    found = find_payee(body.to, user)
    profile = ledger.ensure_profile(user)
    try:
        ledger.transfer(user, rewards.payer_name(profile), found, currency, amount, body.note.strip()[:140])
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {currency}.")
    return {"sentTo": found["name"], **statement(user.sub, is_admin(user))}


# Requests: ask someone (or anyone with the link or QR) for money; they pay it from their balance in one tap

def public_request(request: dict, user: User) -> dict:
    mine = request["from"] == user.sub
    out = {
        "id": request["id"], "fromName": request.get("fromName", ""), "toName": request.get("toName", ""),
        "currency": request["currency"], "amount": money(Decimal(request["amount"]), request["currency"]),
        "note": request.get("note", ""), "status": request["status"], "created": request["created"],
        "mine": mine, "forAnyone": not request.get("to"), "link": f"{mail.SITE_URL}/r/{request['id']}",
    }
    if request["status"] == "paid" and (mine or request.get("paidBy") == user.sub):
        out["payerName"] = request.get("payerName", "")
        out["paidAt"] = request.get("paidAt", "")
    return out


def visible_request(request_id: str, user: User) -> dict:
    """A request the person may see: their own, one asking them, or an open link anyone can pay."""
    request = pay_requests.get(request_id)
    allowed = request and (request["from"] == user.sub or request.get("to") == user.sub
                           or (not request.get("to") and (request["status"] == "open" or request.get("paidBy") == user.sub)))
    if not allowed:
        raise HTTPException(status_code=404, detail="That request isn't there any more, or it's for someone else.")
    return request


class NewRequest(BaseModel):
    amount: str
    currency: str
    note: str = ""
    payer: str = ""  # who should pay (as Send takes it); empty makes a link or QR anyone can pay


@app.post("/api/requests")
def create_request(body: NewRequest, user: User = Depends(checked_user)):
    currency = currency_code(body.currency)
    amount = parse_amount(body.amount, currency)
    payer = find_payee(body.payer, user) if body.payer.strip() else None
    profile = ledger.ensure_profile(user)
    request = pay_requests.create(user.sub, rewards.payer_name(profile) or profile.get("name", ""), currency, amount,
                                  body.note.strip()[:140], payer)
    notified = False
    if payer:
        payer_profile = ledger.get_item(f"USER#{payer['sub']}", "PROFILE") or {}
        notified = mail.payment_request(payer_profile, request, f"{money(amount, currency)} {currency}")
    return {"request": public_request(request, user), "notified": notified}


@app.get("/api/requests")
def list_requests(user: User = Depends(current_user)):
    return {
        "incoming": [public_request(r, user) for r in pay_requests.incoming(user.sub)],
        "outgoing": [public_request(r, user) for r in pay_requests.outgoing(user.sub)],
    }


@app.get("/api/requests/{request_id}")
def get_request(request_id: str, user: User = Depends(current_user)):
    return {"request": public_request(visible_request(request_id, user), user)}


@app.post("/api/requests/{request_id}/pay")
def pay_request(request_id: str, user: User = Depends(checked_user)):
    request = visible_request(request_id, user)
    if request["from"] == user.sub:
        raise ValueError("That's your own request. Share it with the person who should pay.")
    if request["status"] != "open":
        raise HTTPException(status_code=409, detail=f"This request was already {request['status']}.")
    profile = ledger.ensure_profile(user)
    try:
        pay_requests.pay(request, user.sub, rewards.payer_name(profile) or profile.get("name", ""))
    except pay_requests.NotOpen:
        raise HTTPException(status_code=409, detail="This request was just paid or closed, so nothing was taken.")
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {request['currency']}. Add money or convert some first.")
    paid = pay_requests.get(request_id) or request
    return {"request": public_request(paid, user), **statement(user.sub, is_admin(user))}


@app.post("/api/requests/{request_id}/decline")
def decline_request(request_id: str, user: User = Depends(checked_user)):
    request = visible_request(request_id, user)
    if request.get("to") != user.sub:
        raise ValueError("Only the person asked can decline a request.")
    return close_request(request, "declined", user)


@app.post("/api/requests/{request_id}/cancel")
def cancel_request(request_id: str, user: User = Depends(checked_user)):
    request = visible_request(request_id, user)
    if request["from"] != user.sub:
        raise ValueError("Only the person who asked can cancel a request.")
    return close_request(request, "cancelled", user)


def close_request(request: dict, status: str, user: User) -> dict:
    try:
        pay_requests.close(request["id"], status)
    except pay_requests.NotOpen:
        raise HTTPException(status_code=409, detail="This request was already paid or closed.")
    return {"request": public_request(pay_requests.get(request["id"]) or request, user)}


@app.get("/api/paycode")
def my_pay_code(user: User = Depends(current_user)):
    """The person's own "pay me" code and link, for their QR."""
    profile = ledger.ensure_profile(user)
    code = pay_requests.pay_code(user.sub, profile)
    return {"code": code, "link": f"{mail.SITE_URL}/to/{code}", "name": rewards.payer_name(profile) or profile.get("name", "")}


@app.get("/api/currencies")
def currencies():
    return {"currencies": {c: exponent(c) for c in sorted(rates.usd_rates()["rates"])}}


def site_origin(request: Request) -> str:
    origin = request.headers.get("origin") or ""
    return origin if origin in ALLOWED_ORIGINS else ALLOWED_ORIGINS[0]


def stripe_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except stripe_client.StripeError as error:
        raise HTTPException(status_code=502, detail=str(error))


def plaid_payouts(email: str) -> bool:
    """Bank payouts go through Plaid once its production keys are set. A sandbox payout takes real ledger money to one
    of Plaid's pretend banks, where it never arrives, so sandbox keys offer payouts to admins only when the lyrpay/plaid
    secret also says "sandbox_payouts": true (or PLAID_SANDBOX_PAYOUTS=1), for a deliberate test."""
    current = plaid_client.env()
    testing = os.getenv("PLAID_SANDBOX_PAYOUTS") == "1" or bool((plaid_client.keys() or {}).get("sandbox_payouts"))
    return current == "production" or (current == "sandbox" and testing and bool(email) and email in ADMIN_EMAILS)


def plaid_bank(profile: dict) -> dict | None:
    """The bank account the person linked through Plaid, if it belongs to the Plaid environment in use."""
    bank = profile.get("bank")
    return bank if bank and bank.get("env") == plaid_client.env() else None


def plaid_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except plaid_client.PlaidError as error:
        raise HTTPException(status_code=502, detail=str(error))


# A Stripe payout takes days, so once the transfer is made Stripe is asked about it at most this often
PAYOUT_CHECK_SECONDS = int(os.getenv("PAYOUT_CHECK_SECONDS", "600"))


def send_withdrawal(tx: dict, profile: dict) -> str:
    """Make sure the transfer for a pending withdrawal exists and record the outcome:
    'paid', 'failed' (balance restored) or 'pending' (the answer is still unknown, or the bank hasn't got it yet)."""
    by_stripe = tx.get("rail") not in ("plaid", "wise")
    if not ledger.claim_check(tx, PAYOUT_CHECK_SECONDS if by_stripe and tx.get("reference") else None):
        return "pending"  # another request is asking the provider about it right now
    if tx.get("rail") == "plaid":
        return send_plaid_withdrawal(tx, profile)
    if tx.get("rail") == "wise":
        return send_wise_withdrawal(tx)
    if tx.get("reference"):
        return check_stripe_payout(tx)  # already sent: only its payout is asked about, never a second transfer
    account_id = profile.get("payoutAccount")
    if not account_id:
        return "pending"
    try:
        transfer = stripe_client.find_transfer(account_id, tx["id"]) or stripe_client.transfer_to(
            account_id, -tx["amount"], tx["currency"], tx["id"], int(tx.get("attempt", 0)),
        )
    except stripe_client.StripeError as error:
        if not error.definitive:
            return "pending"
        if error.code == "balance_insufficient":
            # Lyrpay's Stripe balance is still clearing recent top-ups. Paid from one of the person's own card top-ups,
            # Stripe makes the transfer at once and funds it when that top-up clears; with none that fits, it waits
            # and the sweep sends it later
            transfer = transfer_from_topup(tx, account_id)
            if transfer:
                send_instant(tx, account_id, transfer)
                ledger.note_transfer(tx, transfer["id"])
                return "pending"
            logger.warning("Withdrawal %s waits: Stripe's available balance is too low (%s)", tx["id"], error)
            ledger.note_attempt(tx)
            return "pending"
        logger.warning("Withdrawal %s refused by Stripe: %s", tx["id"], error)
        ledger.fail_withdrawal(tx)
        return "failed"
    send_instant(tx, account_id, transfer)
    # The money is on the person's Stripe account now, not in their bank: the line stays pending until it's paid out
    ledger.note_transfer(tx, transfer["id"])
    return "pending"


def check_stripe_payout(tx: dict) -> str:
    """Finish a withdrawal once Stripe has paid it to the bank. When the bank refuses it, the money is taken back from
    the person's Stripe account first and only then put on their balance, so they never have it twice."""
    try:
        transfer = stripe_client.get_transfer(tx["reference"])
        outcome = "failed" if transfer.get("reversed") else stripe_client.payout_outcome(transfer, tx.get("payout") or "")
    except stripe_client.StripeError as error:
        logger.warning("Withdrawal %s: asking about its payout: %s", tx["id"], error)
        return "pending"
    if outcome == "paid":
        ledger.finish_withdrawal(tx, tx["reference"])
        return "paid"
    if outcome != "failed":
        return "pending"
    if not transfer.get("reversed"):
        try:
            stripe_client.take_back_transfer(tx["reference"], tx["id"])
        except stripe_client.StripeError as error:
            logger.warning("Withdrawal %s: the bank refused it and transfer %s couldn't be taken back: %s",
                           tx["id"], tx["reference"], error)
            ledger.note_bank_refused(tx)
            return "pending"
    logger.warning("Withdrawal %s: the bank refused it, back on the balance", tx["id"])
    ledger.fail_withdrawal(tx)
    return "failed"


# Stripe's price for an instant payout from a Connect platform (stripe.com/connect/pricing: "1% of payout volume"),
# passed on to the person at cost
INSTANT_FEE_BPS = Decimal(os.getenv("INSTANT_FEE_BPS", "100"))
INSTANT_MIN, INSTANT_MAX = Decimal("0.50"), Decimal("9999")  # per payout, in US dollars


def instant_fee(amount: Decimal, currency: str) -> Decimal:
    return (amount * INSTANT_FEE_BPS / 10000).quantize(Decimal(1).scaleb(-exponent(currency)), rounding=ROUND_UP)


def send_instant(tx: dict, account_id: str, transfer: dict):
    """For an instant withdrawal, once its transfer is made: pay the person's card or bank in minutes, less the fee, then
    take the fee back from the transfer. When Stripe can't pay it instantly the whole transfer goes on the usual
    schedule and no fee is taken. Never fails the withdrawal itself: the money is already on its way either way."""
    if tx.get("speed") != "instant" or tx.get("instant"):
        return
    amount, currency = -tx["amount"], tx["currency"]
    fee = Decimal(str(tx.get("fee") or 0))
    net = amount - fee
    try:
        destination = stripe_client.instant_destination(account_id, currency)
        if not destination or stripe_client.instant_available(account_id, currency) < net:
            # e.g. a transfer paid from a card top-up that hasn't cleared yet
            logger.info("Withdrawal %s: instant payout not possible now, sent on the usual schedule", tx["id"])
            ledger.note_instant(tx, "standard")
            return
        payout = stripe_client.instant_payout(account_id, net, currency, destination, tx["id"])
    except stripe_client.StripeError as error:
        logger.warning("Withdrawal %s: instant payout refused (%s), sent on the usual schedule", tx["id"], error)
        ledger.note_instant(tx, "standard")
        return
    ledger.note_instant(tx, "sent", payout["id"])
    if fee > 0:
        try:
            stripe_client.reverse_transfer(transfer["id"], fee, currency, tx["id"])
        except stripe_client.StripeError as error:
            # The fee stays with the person and reaches them on the usual schedule: Lyrpay pays Stripe's fee this time
            logger.warning("Withdrawal %s: couldn't take back the instant fee from %s: %s", tx["id"], transfer["id"], error)


TOPUPS_TO_TRY = 5


def transfer_from_topup(tx: dict, account_id: str) -> dict | None:
    """A Stripe transfer for this withdrawal paid from one of the person's own recent card top-ups (source_transaction),
    so it exists in Stripe at once; None when no top-up in the same currency covers it or Stripe takes none of them."""
    sub, amount, currency = tx["pk"].removeprefix("USER#"), -tx["amount"], tx["currency"]
    needed = stripe_client.stripe_amount(amount, currency)
    topups = [t for t in ledger.transactions(sub, 100)
              if t["kind"] == "topup" and t.get("status", "paid") == "paid" and t["currency"] == currency
              and str(t.get("reference", "")).startswith(("cs_", "pi_")) and t["amount"] >= amount]
    for topup in topups[:TOPUPS_TO_TRY]:
        try:
            charge = stripe_client.checkout_charge(topup["reference"])
            if not charge or charge["currency"] != currency.lower() or charge["amount"] < needed:
                continue
            transfer = stripe_client.transfer_to(account_id, amount, currency, tx["id"], source_transaction=charge["id"])
        except stripe_client.StripeError as error:
            if not error.definitive:
                return None  # unknown: ask again next time rather than try another top-up now
            logger.info("Withdrawal %s: top-up %s can't fund it (%s)", tx["id"], topup["id"], error)
            continue
        logger.info("Withdrawal %s sent at once, funded by top-up %s (charge %s)", tx["id"], topup["id"], charge["id"])
        return transfer
    return None


def send_plaid_withdrawal(tx: dict, profile: dict) -> str:
    """Plaid sends the ACH credit; the line stays pending until Plaid posts it to the bank network."""
    bank = plaid_bank(profile)
    if not bank and not tx.get("reference"):
        logger.warning("Withdrawal %s: the Plaid bank account is gone", tx["id"])
        return "pending"
    try:
        if tx.get("reference"):
            transfer = plaid_client.get_transfer(tx["reference"])
        else:
            transfer = plaid_client.pay_out(bank["access"], bank["account"], -tx["amount"], profile.get("name", ""), tx["id"])
            # From now on only its status is asked for, never a second payout
            ledger.note_transfer(tx, transfer["id"])
    except plaid_client.PlaidError as error:
        # A transfer Plaid already has is never written off on an error; only one Plaid refused to make
        if not error.definitive or tx.get("reference"):
            logger.warning("Withdrawal %s: %s", tx["id"], error)
            return "pending"
        logger.warning("Withdrawal %s refused by Plaid: %s", tx["id"], error)
        ledger.fail_withdrawal(tx)
        return "failed"
    if transfer["status"] in ("failed", "cancelled", "returned"):
        ledger.fail_withdrawal(tx)
        return "failed"
    if transfer["status"] in ("posted", "settled", "funds_available"):
        ledger.finish_withdrawal(tx, transfer["id"])
        return "paid"
    return "pending"


def send_wise_withdrawal(tx: dict) -> str:
    """Wise makes the transfer, Lyrpay pays it from its Wise balance, and the line stays pending until Wise has sent it
    to the bank. A transfer Wise refuses, cancels or gets back puts the money back on the balance."""
    try:
        if not tx.get("reference"):
            recipient = int(tx["recipient"])
            offer = wise_client.quote(target=tx["currency"], source_amount=Decimal(str(tx["source"])), recipient=recipient)
            # The same withdrawal always makes the same transfer (customerTransactionId), however often this runs
            transfer = wise_client.create_transfer(recipient=recipient, quote_id=offer["id"], reference=tx["id"])
            ledger.note_transfer(tx, str(transfer["id"]))
        else:
            transfer = wise_client.get_transfer(int(tx["reference"]))
    except wise_client.WiseError as error:
        if not error.definitive or tx.get("reference"):
            logger.warning("Withdrawal %s: %s", tx["id"], error)
            return "pending"
        logger.warning("Withdrawal %s refused by Wise: %s", tx["id"], error)
        ledger.fail_withdrawal(tx)
        return "failed"
    status = transfer.get("status", "")
    if status == "incoming_payment_waiting":
        status = fund_wise(tx, int(tx["reference"]))
    if status in wise_client.FAILED:
        ledger.fail_withdrawal(tx)
        return "failed"
    if status in wise_client.SENT:
        ledger.finish_withdrawal(tx, tx["reference"])
        return "paid"
    return "pending"


def fund_wise(tx: dict, transfer_id: int) -> str:
    """Pay a Wise transfer from Lyrpay's Wise balance; the transfer's status afterwards."""
    try:
        wise_client.fund(transfer_id)
        return "processing"
    except wise_client.WiseError as error:
        if not error.definitive:
            logger.warning("Withdrawal %s: paying Wise transfer %s: %s", tx["id"], transfer_id, error)
            return "incoming_payment_waiting"
        # Refused. Maybe it was paid meanwhile (another request got there first): only an unpaid transfer is cancelled
        logger.warning("Withdrawal %s: Wise wouldn't pay transfer %s from the balance: %s", tx["id"], transfer_id, error)
        try:
            if wise_client.get_transfer(transfer_id).get("status") != "incoming_payment_waiting":
                return wise_client.get_transfer(transfer_id).get("status", "")
            wise_client.cancel(transfer_id)
            return "cancelled"
        except wise_client.WiseError as again:
            logger.warning("Withdrawal %s: %s", tx["id"], again)
            return "incoming_payment_waiting"


@app.get("/api/track/{number}")
def track(number: str, user: User = Depends(checked_user)):
    """One of the person's payments by its tracking number (LP-XXXX-XXXX-XXXX-XXXX, from the app or a receipt email).
    A withdrawal or bank top-up still on its way is checked with its provider first, so each look is live."""
    tx_id = ledger.tx_id_from_tracking(number)
    tx = ledger.find_tx(user.sub, tx_id) if tx_id else None
    if not tx:
        raise HTTPException(status_code=404, detail="No payment of yours has that tracking number.")
    if tx.get("status") == "pending" and tx.get("queue"):
        try:
            if tx["kind"] == "withdraw":
                send_withdrawal(tx, ledger.ensure_profile(user))
            elif tx["kind"] == "topup":
                check_topup(tx)
        except Exception:
            logger.exception("Tracking %s: checking with the provider failed", tx["id"])
        tx = ledger.find_tx(user.sub, tx["id"]) or tx
    # Shaped like a statement line (amounts as text), since the wallet shows it with the same code
    return {"tx": public_line(tx, is_admin(user))}


def settle_withdrawals(sub: str, profile: dict):
    """Finish withdrawals still pending, each time the person opens their wallet."""
    for tx in ledger.pending(sub, "withdraw"):
        try:
            send_withdrawal(tx, profile)
        except Exception:
            logger.exception("Settling withdrawal %s failed", tx["id"])


def check_topup(tx: dict) -> str:
    """Ask Stripe about a pending bank top-up and record the outcome: 'paid' (credited), 'failed' (the bank didn't
    pay) or 'pending' (still on its way)."""
    sub, session_id = tx["pk"].removeprefix("USER#"), tx["reference"]
    if session_id.startswith("paypal_"):
        return check_paypal_topup(sub, tx)
    if session_id.startswith("dlocal_"):
        return check_dlocal_topup(sub, tx)
    try:
        if session_id.startswith("pi_"):
            status = settle_charge(sub, stripe_client.get_payment_intent(session_id))[0]
            if status == "failed":
                ledger.fail_topup(tx)
            return status if status in ("paid", "failed") else "pending"
        session = stripe_client.get_checkout(session_id)
        if session.get("payment_status") == "paid":
            credit_checkout(sub, session_id, session)
            return "paid"
        intent = session.get("payment_intent")
        if intent and stripe_client.get_payment_intent(intent)["status"] in ("requires_payment_method", "canceled"):
            ledger.fail_topup(tx)
            return "failed"
    except stripe_client.StripeError as error:
        # Refused (a key without PaymentIntents read) or no answer: ask again next time
        logger.warning("Checking top-up %s: %s", session_id, error)
    return "pending"


def check_paypal_topup(sub: str, tx: dict) -> str:
    """A PayPal payment PayPal was holding: credited once it completes, marked failed if it's declined."""
    ref = tx["reference"]
    order_id, record = paypal_order(ref)
    if not record.get("capture") or record.get("env") != paypal_client.env():
        return "pending"
    try:
        capture = paypal_client.get_capture(record["capture"])
    except paypal_client.PayPalError as error:
        logger.warning("Checking PayPal top-up %s: %s", ref, error)
        return "pending"
    outcome = settle_paypal(sub, ref, order_id, record, capture)
    if outcome == "paid":
        credit_payment(sub, ref, record["currency"], Decimal(record["amount"]), record.get("coupon", ""), "PayPal")
    return outcome


def settle_topups(sub: str):
    """Credit bank top-ups that have arrived, each time the person opens their wallet."""
    for tx in ledger.pending(sub, "topup"):
        try:
            check_topup(tx)
        except Exception:
            logger.exception("Checking top-up %s failed", tx["id"])


def sweep(queue: str, settle) -> dict:
    """Scheduled: settle everyone's pending withdrawals or bank top-ups, including people who haven't come back."""
    outcomes = {"paid": 0, "failed": 0, "pending": 0, "errors": 0}
    for indexed in ledger.all_pending(queue):
        # The index is eventually consistent; act only on what the table says now
        tx = ledger.get_item(indexed["pk"], indexed["sk"])
        if not tx or tx.get("status") != "pending":
            continue
        try:
            outcomes[settle(tx)] += 1
        except Exception:
            logger.exception("Settling %s %s failed", queue, tx["id"])
            outcomes["errors"] += 1
    return outcomes


def sweep_withdrawals() -> dict:
    return sweep("withdraw", lambda tx: send_withdrawal(tx, ledger.get_item(tx["pk"], "PROFILE") or {}))


def sweep_topups() -> dict:
    return sweep("topup", check_topup)


def link_bank(sub: str, profile: dict) -> dict | None:
    """Save the bank account picked on the person's Plaid page once they've finished there."""
    link_token = profile.get("bankLink")
    if link_token:
        account = plaid_call(plaid_client.linked_account, link_token)
        if account:
            access = plaid_call(plaid_client.exchange, account["public_token"])
            bank = {"access": access, "account": account["account_id"], "label": account["label"], "env": plaid_client.env()}
            profile = ledger.update_profile(sub, bank=bank, bankLink="")
    return plaid_bank(profile)


# Until the Stripe account is signed up for Connect and its platform profile is complete, Stripe refuses to make payout
# accounts. Each instance remembers the refusal for a while and offers no bank setup meanwhile, then asks again so
# Connect being ready is picked up.
CONNECT_OFF_FOR = 600
_connect_off_until = 0.0
CONNECT_OFF = "Bank withdrawals are coming soon."
CONNECT_NOT_READY = re.compile(r"signed up for Connect|platform profile", re.IGNORECASE)


def connect_off() -> bool:
    return time.monotonic() < _connect_off_until


def wise_payouts(email: str) -> bool:
    """Wise withdrawals once its token is set: a live token for everyone (the secret's old admins_only trial flag is
    no longer followed), sandbox only for admins, so no real balance is ever sent to a pretend bank. A payout Lyrpay's
    Wise balance can't cover is cancelled and the money goes back on the person's balance (fund_wise)."""
    current = wise_client.env()
    admin = bool(email) and email in ADMIN_EMAILS
    return admin if current == "sandbox" else current == "live"


def wise_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except wise_client.WiseError as error:
        raise HTTPException(status_code=400 if error.definitive else 502, detail=str(error))


def wise_recipients(profile: dict) -> dict:
    """The person's bank accounts saved with Wise, by currency, for the Wise environment in use."""
    return {c: r for c, r in (profile.get("wiseRecipients") or {}).items() if r.get("env") == wise_client.env()}


def wise_info(user: User, profile: dict) -> dict | None:
    if not wise_payouts(user.email):
        return None
    return {"test": wise_client.env() == "sandbox", "accounts": {c: r["label"] for c, r in wise_recipients(profile).items()}}


@app.get("/api/payouts")
def payouts(user: User = Depends(checked_user)):
    """Whether the person can withdraw yet, and in which currency."""
    profile = ledger.ensure_profile(user)
    try:
        return {**payouts_main(user, profile), "wise": wise_info(user, profile)}
    except HTTPException:
        if not wise_payouts(user.email):
            raise
        # Stripe unreachable or refusing: Wise still works
        return {"status": "unavailable", "currency": "USD", "provider": "stripe", "wise": wise_info(user, profile)}


def payouts_main(user: User, profile: dict) -> dict:
    if plaid_payouts(user.email):
        bank = link_bank(user.sub, profile)
        return {"status": "ready" if bank else "none", "currency": "USD", "provider": "plaid",
                "bank": bank["label"] if bank else "", "test": plaid_client.env() == "sandbox"}
    currency = stripe_call(stripe_client.platform)["currency"]
    account_id = profile.get("payoutAccount")
    if not account_id:
        return {"status": "unavailable" if connect_off() else "none", "currency": currency, "provider": "stripe"}
    account = stripe_call(stripe_client.get_account, account_id)
    ready = account.get("payouts_enabled") and account.get("capabilities", {}).get("transfers") == "active"
    return {"status": "ready" if ready else "incomplete", "currency": currency, "provider": "stripe",
            "instant": bool(ready) and instant_offered(account_id, currency), "instantFeeBps": int(INSTANT_FEE_BPS)}


def instant_offered(account_id: str, currency: str) -> bool:
    """Whether the person's card or bank takes instant payouts (US dollars only). False when Stripe won't say."""
    if currency != "USD":
        return False
    try:
        return stripe_client.instant_destination(account_id, currency) is not None
    except stripe_client.StripeError as error:
        logger.warning("Stripe wouldn't list the payout accounts of %s: %s", account_id, error)
        return False


class Onboard(BaseModel):
    # The mobile app: Plaid ends on its own done screen and the person switches back, instead of landing on the website
    app: bool = False


@app.post("/api/payouts/onboard")
def payouts_onboard(request: Request, body: Onboard | None = None, user: User = Depends(checked_user)):
    """A page where the person adds their bank account: Plaid's, or Stripe's (which also checks their identity)."""
    profile = ledger.ensure_profile(user)
    if plaid_payouts(user.email):
        redirect = None if body and body.app else f"{site_origin(request)}/?payouts=done"
        link = plaid_call(plaid_client.hosted_link, user.sub, redirect)
        ledger.update_profile(user.sub, bankLink=link["link_token"])
        return {"url": link["hosted_link_url"]}
    account_id = profile.get("payoutAccount")
    if not account_id:
        if not profile.get("country"):
            raise ValueError("Choose your country first.")
        if connect_off():
            raise HTTPException(status_code=503, detail=CONNECT_OFF)
        try:
            account = stripe_client.create_connected_account(user_sub=user.sub, email=user.email, country=profile["country"])
        except stripe_client.StripeError as error:
            if not (error.definitive and CONNECT_NOT_READY.search(str(error))):
                raise HTTPException(status_code=502, detail=str(error))
            global _connect_off_until
            _connect_off_until = time.monotonic() + CONNECT_OFF_FOR
            # Only the admin needs Stripe's reason
            logger.warning("Stripe Connect isn't ready for this account: %s", error)
            raise HTTPException(status_code=503, detail=CONNECT_OFF)
        account_id = account["id"]
        ledger.update_profile(user.sub, payoutAccount=account_id)
    return {"url": stripe_call(stripe_client.onboarding_link, account_id, site_origin(request))}


class WiseForm(BaseModel):
    currency: str
    details: dict = {}


@app.post("/api/wise/requirements")
def wise_requirements(body: WiseForm, user: User = Depends(checked_user)):
    """Wise's bank details form for a currency: the kinds of account it can pay there, each with its fields. Sent
    again with what's filled in when a field changes the rest of the form."""
    if not wise_payouts(user.email):
        raise HTTPException(status_code=503, detail="Wise withdrawals aren't switched on yet.")
    currency = currency_code(body.currency)
    # Before asking for bank details, make sure Wise will pay out in this currency at all
    if not wise_client.route_open(currency):
        raise HTTPException(status_code=409, detail=wise_client.route_message(currency))
    return {"currency": currency, "types": wise_call(wise_client.requirements, currency, Decimal(100), body.details or None)}


class WiseRecipient(BaseModel):
    currency: str
    type: str
    details: dict


def recipient_label(holder: str, kind: str, details: dict) -> str:
    """A name for a saved bank account that doesn't show the full number: the holder and the last digits."""
    numbers = [str(v) for k, v in details.items() if isinstance(v, (str, int)) and any(
        w in k.lower() for w in ("iban", "accountnumber", "account_number", "number", "phone", "email", "clabe", "ifsc"))]
    tail = next((n.replace(" ", "")[-4:] for n in numbers if len(n.replace(" ", "")) >= 4), "")
    return f"{holder} · {kind.replace('_', ' ')}{f' ••{tail}' if tail else ''}"


@app.post("/api/wise/recipient")
def wise_recipient(body: WiseRecipient, user: User = Depends(checked_user)):
    """Save the person's bank account with Wise for withdrawals in that currency (replacing one saved before)."""
    if not wise_payouts(user.email):
        raise HTTPException(status_code=503, detail="Wise withdrawals aren't switched on yet.")
    currency = currency_code(body.currency)
    flat = {k: v for k, v in body.details.items() if isinstance(v, (str, int, float, bool))}
    holder = str(flat.pop("accountHolderName", "") or "").strip()
    if not holder:
        raise ValueError("Enter the account holder's full name.")
    if not re.match(r"^[a-z0-9_]{2,40}$", body.type):
        raise ValueError("Choose the kind of bank account.")
    flat.setdefault("legalType", "PRIVATE")
    nested = wise_client.nest(flat)
    account = wise_call(wise_client.create_recipient, currency=currency, kind=body.type, holder=holder, details=nested)
    saved = {**(ledger.ensure_profile(user).get("wiseRecipients") or {}),
             currency: {"id": account["id"], "label": recipient_label(holder, body.type, flat), "env": wise_client.env()}}
    profile = ledger.update_profile(user.sub, wiseRecipients=saved)
    return {"wise": wise_info(user, profile)}


def wise_source_amount(amount: Decimal, currency: str) -> Decimal:
    """What a withdrawal of `amount` in `currency` takes from Lyrpay's Wise balance, at the mid-market rate."""
    try:
        return quantize(amount * rates.rate(currency, wise_client.source()), wise_client.source())
    except KeyError:
        raise ValueError(f"Withdrawals in {currency} aren't available.")


@app.get("/api/wise/quote")
def wise_quote(currency: str, amount: str, user: User = Depends(checked_user)):
    """What arrives in the bank for a Wise withdrawal, after Wise's fee."""
    if not wise_payouts(user.email):
        raise HTTPException(status_code=503, detail="Wise withdrawals aren't switched on yet.")
    currency = currency_code(currency)
    value = parse_amount(amount, currency)
    recipient = wise_recipients(ledger.ensure_profile(user)).get(currency)
    offer = wise_call(wise_client.quote, target=currency, source_amount=wise_source_amount(value, currency),
                      recipient=int(recipient["id"]) if recipient else None)
    fee = quantize(offer["fee"] * rates.rate(wise_client.source(), currency), currency)
    return {"currency": currency, "amount": money(value, currency), "receive": money(offer["receive"], currency),
            "fee": money(fee, currency), "notice": offer["warning"]}


class Withdraw(BaseModel):
    amount: str
    currency: str = ""
    rail: str = ""  # "wise" for a withdrawal through Wise, in `currency`
    speed: str = ""  # "instant": Stripe pays the person's card or bank in minutes, for INSTANT_FEE_BPS


@app.post("/api/withdraw")
def withdraw(body: Withdraw, user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    require_kyc(profile)
    if body.rail == "wise":
        return withdraw_wise(body, user, profile)
    if plaid_payouts(user.email):
        bank = plaid_bank(profile)
        if not bank:
            raise HTTPException(status_code=409, detail="Add your bank account first.")
        currency, details = "USD", {"rail": "plaid", "counterparty": bank["label"]}
    else:
        account_id = profile.get("payoutAccount")
        if not account_id:
            raise HTTPException(status_code=409, detail="Set up bank payouts first.")
        account = stripe_call(stripe_client.get_account, account_id)
        if not account.get("payouts_enabled"):
            raise HTTPException(status_code=409, detail="Finish setting up bank payouts first.")
        currency, details = stripe_call(stripe_client.platform)["currency"], {}
    amount = parse_amount(body.amount, currency)
    if body.speed == "instant":
        if "rail" in details or not instant_offered(account_id, currency):
            raise HTTPException(status_code=409, detail="Instant withdrawals aren't available for your bank. Choose standard.")
        fee = instant_fee(amount, currency)
        if not INSTANT_MIN <= amount - fee <= INSTANT_MAX:
            raise ValueError(f"Instant withdrawals are from {money_text(INSTANT_MIN + instant_fee(INSTANT_MIN, currency), currency)} "
                             f"to {money_text(INSTANT_MAX, currency)}.")
        details = {**details, "speed": "instant", "fee": fee}
    try:
        tx = ledger.start_withdrawal(user.sub, currency, amount, **details)
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {currency}. Convert to {currency} first.")
    outcome = send_withdrawal(tx, profile)
    if outcome == "failed":
        raise HTTPException(status_code=502, detail="The bank transfer was refused, so nothing left your balance.")
    # instant: "sent" (arriving in minutes, less the fee), "standard" (couldn't go instantly, so no fee), "" otherwise
    instant = tx.get("instant", "")
    return {"withdrawn": money(amount, currency), "currency": currency, "status": outcome, "instant": instant,
            "sent": bool(tx.get("reference")),
            "fee": money(Decimal(str(tx.get("fee") or 0)) if instant == "sent" else Decimal(0), currency),
            **statement(user.sub, is_admin(user))}


def withdraw_wise(body: Withdraw, user: User, profile: dict) -> dict:
    if not wise_payouts(user.email):
        raise HTTPException(status_code=503, detail="Wise withdrawals aren't switched on yet.")
    currency = currency_code(body.currency)
    amount = parse_amount(body.amount, currency)
    recipient = wise_recipients(profile).get(currency)
    if not recipient:
        raise HTTPException(status_code=409, detail=f"Add a bank account for {currency} first.")
    source_amount = wise_source_amount(amount, currency)
    try:
        tx = ledger.start_withdrawal(user.sub, currency, amount, rail="wise", counterparty=recipient["label"],
                                     recipient=int(recipient["id"]), source=source_amount)
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {currency}.")
    outcome = send_wise_withdrawal(tx)
    if outcome == "failed":
        raise HTTPException(status_code=502, detail="Wise refused the transfer, so nothing left your balance.")
    return {"withdrawn": money(amount, currency), "currency": currency, "status": outcome, **statement(user.sub, is_admin(user))}


# ── Rewards: referrals and gift cards ────────────────────────────────────────

@app.get("/api/rewards")
def my_rewards(user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    return {
        "referral": rewards.referral_summary(profile, mail.SITE_URL),
        "referredBy": bool(profile.get("referredBy")),
        "points": rewards.points_summary(profile, {tx["kind"] for tx in ledger.transactions(user.sub, 500)}),
        "giftCards": rewards.gift_cards_bought(user.sub),
        "limits": {"giftMinUsd": str(rewards.GIFT_MIN_USD), "giftMaxUsd": str(rewards.GIFT_MAX_USD)},
        "bitcoin": {"available": btc_rewards.available(is_admin(user)), "minPoints": btc_rewards.MIN_POINTS,
                    "email": profile.get("coinbaseEmail") or user.email or "", "history": btc_rewards.history(user.sub)},
    }


# ── Pay with Lyrpay: the Lyr apps take payments from Lyrpay balances (merchants.py) ──

def merchant_auth(authorization: str = Header(default="")) -> dict:
    return merchants.authenticate(authorization)


@app.post("/api/v1/payments")
def merchant_create_payment(body: dict, merchant: dict = Depends(merchant_auth)):
    """An app opens a payment: {amount, currency, reference, description, returnUrl, cancelUrl, customerEmail?,
    expiresInMinutes?, metadata?}. Send the customer to the url it returns."""
    return merchants.create_payment(merchant, body, parse_amount, currency_code)


@app.get("/api/v1/payments/{payment_id}")
def merchant_get_payment(payment_id: str, merchant: dict = Depends(merchant_auth)):
    return merchants.public_payment(merchants.for_merchant(merchant, payment_id))


@app.post("/api/v1/payments/{payment_id}/refund")
def merchant_refund(payment_id: str, body: dict | None = None, merchant: dict = Depends(merchant_auth)):
    """Refund all of it, or {"amount": "..."} of it, to the customer's Lyrpay balance."""
    return merchants.refund(merchant, merchants.for_merchant(merchant, payment_id), (body or {}).get("amount"), parse_amount)


@app.get("/api/pay/{payment_id}")
def checkout_page(payment_id: str, user: User = Depends(checked_user)):
    ledger.ensure_profile(user)
    return merchants.checkout_view(merchants.get_payment(payment_id), user.sub)


@app.get("/api/pay/{payment_id}/summary")
def checkout_summary(payment_id: str):
    """What a Lyr app payment is for, before signing in (the sign-in page shows it, and fills in the shop's email)."""
    return merchants.summary(merchants.get_payment(payment_id))


@app.post("/api/pay/{payment_id}/topup")
def checkout_topup(payment_id: str, request: Request, user: User = Depends(checked_user)):
    """Top up exactly what's missing to pay this payment, by card; Stripe brings the person back to the payment."""
    item = merchants.get_payment(payment_id)
    view = merchants.checkout_view(item, user.sub)
    if view["status"] != "pending":
        raise HTTPException(status_code=409, detail="This payment is no longer open.")
    currency = item["currency"]
    missing = item["amount"] - Decimal(view["balance"])
    if missing <= 0:
        raise ValueError("You already have enough to pay.")
    least = (MIN_TOPUP_USD * rates.rate("USD", currency)).quantize(Decimal(1).scaleb(-exponent(currency)), rounding=ROUND_UP)
    amount = max(missing, least).quantize(Decimal(1).scaleb(-exponent(currency)), rounding=ROUND_UP)
    session = start_checkout(user, amount, currency, site_origin(request), "", return_path=f"/pay/{payment_id}")
    return {"url": session["url"], "amount": money(amount, currency), "currency": currency}


@app.post("/api/pay/{payment_id}/approve")
def checkout_approve(payment_id: str, user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    redirect = merchants.approve(merchants.get_payment(payment_id), user.sub, profile.get("name") or user.name, user.email)
    return {"redirect": redirect, **statement(user.sub, is_admin(user))}


@app.post("/api/pay/{payment_id}/cancel")
def checkout_cancel(payment_id: str, user: User = Depends(checked_user)):
    return {"redirect": merchants.cancel(merchants.get_payment(payment_id))}


@app.get("/api/admin/merchants")
def admin_merchants(_: User = Depends(admin_user)):
    return {"merchants": merchants.merchants(), "payments": merchants.recent_payments()}


@app.post("/api/admin/merchants")
def admin_save_merchant(body: dict, admin: User = Depends(admin_user)):
    """Make or change a merchant; a new one (or rotate: true) returns its secret key and webhook secret, once."""
    return merchants.save_merchant(body, admin.email)


class PointsRedeem(BaseModel):
    points: int


@app.post("/api/points/redeem")
def redeem_points(body: PointsRedeem, user: User = Depends(checked_user)):
    usd = rewards.redeem_points(user.sub, body.points)
    return {"usd": money(usd, "USD"), **statement(user.sub, is_admin(user))}


class PointsToBitcoin(BaseModel):
    points: int
    email: str


@app.post("/api/points/bitcoin")
def redeem_points_as_bitcoin(body: PointsToBitcoin, user: User = Depends(checked_user)):
    """Send the points' worth in BTC to the person's Coinbase account (btc_rewards.py)."""
    if not btc_rewards.available(is_admin(user)):
        raise HTTPException(status_code=409, detail="Bitcoin rewards are coming soon.")
    ledger.ensure_profile(user)
    reward = btc_rewards.redeem(user.sub, body.points, body.email)
    ledger.update_profile(user.sub, coinbaseEmail=reward["to"])
    if reward["status"] == "failed":
        raise HTTPException(status_code=502, detail=f"Coinbase couldn't send it, so your points are back. {reward['reason']}")
    return {"reward": reward}


class ReferralClaim(BaseModel):
    code: str


@app.post("/api/referral/claim")
def referral_claim(body: ReferralClaim, user: User = Depends(checked_user)):
    return {"referrer": rewards.claim_referral(ledger.ensure_profile(user), body.code)}


class GiftCardOrder(BaseModel):
    amount: str
    currency: str
    toEmail: str = ""
    toName: str = ""
    message: str = ""


def money_text(amount: Decimal, currency: str) -> str:
    return f"${money(amount, currency)}" if currency == "USD" else f"{money(amount, currency)} {currency}"


@app.post("/api/giftcards")
def buy_gift_card(body: GiftCardOrder, user: User = Depends(checked_user)):
    currency = currency_code(body.currency)
    amount = parse_amount(body.amount, currency)
    details = rewards.clean_gift_card(body.model_dump())
    profile = ledger.ensure_profile(user)
    try:
        card = rewards.buy_gift_card(user.sub, rewards.payer_name(profile) or user.name, currency, amount, details)
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You don't have enough {currency}.")
    except KeyError:
        raise ValueError(f"Gift cards can't be made in {currency} yet.")
    emailed = mail.gift_card(card, money_text(amount, currency))
    return {"card": rewards.public_gift_card(card), "emailed": emailed, **statement(user.sub, is_admin(user))}


class GiftCardCode(BaseModel):
    code: str


@app.post("/api/giftcards/redeem")
def redeem_gift_card(body: GiftCardCode, user: User = Depends(checked_user)):
    ledger.ensure_profile(user)
    card = rewards.redeem_gift_card(user.sub, body.code)
    return {"amount": money(card["amount"], card["currency"]), "currency": card["currency"], "from": card.get("fromName", ""),
            **statement(user.sub, is_admin(user))}


@app.post("/api/giftcards/cancel")
def cancel_gift_card(body: GiftCardCode, user: User = Depends(checked_user)):
    card = rewards.cancel_gift_card(user.sub, body.code)
    return {"amount": money(card["amount"], card["currency"]), "currency": card["currency"], **statement(user.sub, is_admin(user))}


# ── Business accounts ─────────────────────────────────────────────────────────

@app.get("/api/business")
def my_business(user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    return {
        "business": rewards.public_business(profile.get("business")),
        "feeBps": int(rewards.fee_bps(profile, FX_FEE_BPS)), "standardFeeBps": int(FX_FEE_BPS),
        "businessFeeBps": int(min(FX_FEE_BPS, rewards.settings()["businessFeeBps"])), "bulkMax": rewards.BULK_MAX,
    }


@app.post("/api/business/apply")
def apply_business(body: dict, user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    return {"business": rewards.public_business(rewards.apply_business(profile, rewards.clean_business(body)))}


class BulkLine(BaseModel):
    to: str
    amount: str
    note: str = ""


class BulkPay(BaseModel):
    currency: str
    payments: list[BulkLine]


@app.post("/api/business/pay")
def bulk_pay(body: BulkPay, user: User = Depends(checked_user)):
    """An approved business pays up to BULK_MAX people in one go; nothing moves unless every line is valid."""
    profile = ledger.ensure_profile(user)
    if not rewards.is_business(profile):
        raise HTTPException(status_code=403, detail="Bulk payments are for approved business accounts.")
    currency = currency_code(body.currency)
    if not body.payments:
        raise ValueError("Add at least one payment.")
    if len(body.payments) > rewards.BULK_MAX:
        raise ValueError(f"Pay at most {rewards.BULK_MAX} people at once.")
    payments, problems = [], []
    for number, line in enumerate(body.payments, 1):
        try:
            found = ledger.find_recipient(handle_of(line.to))
            if not found:
                raise ValueError("No Lyrpay account uses that email or number.")
            if found["sub"] == user.sub:
                raise ValueError("That's you.")
            payments.append((found, parse_amount(line.amount, currency), line.note.strip()[:140]))
        except ValueError as error:
            problems.append(f"Line {number} ({line.to.strip() or 'empty'}): {error}")
    if problems:
        raise ValueError("Nothing was sent. " + " ".join(problems))
    total = sum((amount for _, amount, _ in payments), Decimal(0))
    try:
        ledger.bulk_transfer(user.sub, rewards.payer_name(profile), currency, payments)
    except ledger.InsufficientFunds:
        raise HTTPException(status_code=409, detail=f"You need {money(total, currency)} {currency} for this batch.")
    return {"paid": len(payments), "total": money(total, currency), "currency": currency, **statement(user.sub, is_admin(user))}


# ── Admin: promo codes, businesses, rewards settings ─────────────────────────

@app.get("/api/admin/coupons")
def admin_coupons(_: User = Depends(admin_user)):
    return {"coupons": rewards.coupons()}


@app.post("/api/admin/coupons")
def admin_create_coupon(body: dict, admin: User = Depends(admin_user)):
    return {"coupon": rewards.public_coupon(rewards.create_coupon(rewards.clean_coupon(body), admin.email))}


class CouponActive(BaseModel):
    active: bool


@app.patch("/api/admin/coupons/{code}")
def admin_toggle_coupon(code: str, body: CouponActive, _: User = Depends(admin_user)):
    return {"coupon": rewards.public_coupon(rewards.set_coupon_active(code, body.active))}


@app.get("/api/admin/businesses")
def admin_businesses(_: User = Depends(admin_user)):
    found = [p for p in ledger.profiles() if p.get("business")]
    # Applications waiting for a decision first, oldest first
    found.sort(key=lambda p: (p["business"].get("status") != "pending", p["business"].get("applied", "")))
    return {"businesses": [
        {"sub": p["pk"].removeprefix("USER#"), "name": p.get("name", ""), "email": p.get("email", ""), "phone": p.get("phone", ""),
         **rewards.public_business(p["business"])}
        for p in found
    ]}


class BusinessReview(BaseModel):
    status: str
    note: str = ""


@app.post("/api/admin/businesses/{sub}/review")
def admin_review_business(sub: str, body: BusinessReview, admin: User = Depends(admin_user)):
    profile = rewards.review_business(sub, body.status, body.note, admin.email)
    mail.business_decision(profile, profile["business"])
    return {"business": rewards.public_business(profile["business"])}


@app.get("/api/admin/settings")
def admin_settings(_: User = Depends(admin_user)):
    return {"settings": rewards.public_settings(rewards.settings()), "standardFeeBps": int(FX_FEE_BPS)}


@app.put("/api/admin/settings")
def admin_save_settings(body: dict, admin: User = Depends(admin_user)):
    return {"settings": rewards.public_settings(rewards.save_settings(body, admin.email)), "standardFeeBps": int(FX_FEE_BPS)}


# ── Super admin: any account's profile, balances and statement ───────────────
# Every change is audited (admin_ops.audit_log). "rebalance" moves the balance by what a statement change makes
# different; without it only the line changes.

def admin_account(sub: str) -> dict:
    found = admin_ops.account(sub)
    return {"account": {**found, "kyc": kyc.public(found["profile"].get("kyc"))}}


class AdminKyc(BaseModel):
    override: str = ""  # "verified", "rejected", or "" to follow the checks again
    note: str = ""


@app.post("/api/admin/users/{sub}/kyc")
def admin_kyc(sub: str, body: AdminKyc, admin: User = Depends(admin_user)):
    if body.override not in ("", "verified", "rejected"):
        raise ValueError("Choose verified, rejected or none.")
    profile = ledger.get_item(f"USER#{sub}", "PROFILE")
    if not profile:
        raise admin_ops.NotFound("No Lyrpay account with that id.")
    current = dict(profile.get("kyc") or {})
    updated = {**current, "override": body.override, "note": body.note.strip()[:300], "reviewedBy": admin.email,
               "reviewedAt": ledger._now()}
    admin_ops.update_profile(admin.email, sub, {"kyc": updated}, f"KYC {body.override or 'cleared'}: {body.note}")
    return admin_account(sub)


def admin_amount(raw: str, currency: str) -> Decimal:
    """A signed amount (zero allowed) in the currency's smallest units."""
    text = (raw or "").strip().replace(",", "")
    negative = text.startswith("-")
    digits = text.lstrip("+-")
    if digits.replace(".", "", 1).isdigit() and Decimal(digits) == 0:
        return Decimal(0)
    amount = parse_amount(digits, currency)
    return -amount if negative else amount


@app.get("/api/admin/users/{sub}")
def admin_get_user(sub: str, _: User = Depends(admin_user)):
    return admin_account(sub)


class AdminProfileEdit(BaseModel):
    fields: dict
    reason: str = ""


@app.patch("/api/admin/users/{sub}")
def admin_edit_user(sub: str, body: AdminProfileEdit, admin: User = Depends(admin_user)):
    admin_ops.update_profile(admin.email, sub, body.fields, body.reason)
    return admin_account(sub)


class AdminDelete(BaseModel):
    reason: str = ""
    confirm: str = ""


@app.post("/api/admin/users/{sub}/delete")
def admin_delete_user(sub: str, body: AdminDelete, admin: User = Depends(admin_user)):
    if body.confirm != "DELETE":
        raise ValueError('Type DELETE to confirm.')
    return {"deleted": admin_ops.delete_account(admin.email, sub, body.reason)}


class AdminBalance(BaseModel):
    currency: str
    amount: str  # adjust: signed change; set: the new balance
    mode: str = "adjust"  # or "set"
    note: str = ""
    allowNegative: bool = False


@app.post("/api/admin/users/{sub}/balance")
def admin_balance(sub: str, body: AdminBalance, admin: User = Depends(admin_user)):
    currency = currency_code(body.currency)
    amount = admin_amount(body.amount, currency)
    if body.mode == "set":
        if amount < 0 and not body.allowNegative:
            raise ValueError("A balance can't be set below zero unless you allow it.")
        admin_ops.set_balance(admin.email, sub, currency, amount, body.note)
    else:
        try:
            admin_ops.adjust(admin.email, sub, currency, amount, body.note, body.allowNegative)
        except ledger.InsufficientFunds:
            raise HTTPException(status_code=409, detail="That would take the balance below zero. Allow a negative balance to do it anyway.")
    return admin_account(sub)


class AdminLine(BaseModel):
    fields: dict = {}
    rebalance: bool = False
    reason: str = ""


@app.post("/api/admin/users/{sub}/transactions")
def admin_add_line(sub: str, body: AdminLine, admin: User = Depends(admin_user)):
    admin_ops.add_transaction(admin.email, sub, body.fields, body.rebalance, body.reason)
    return admin_account(sub)


@app.patch("/api/admin/users/{sub}/transactions/{sk:path}")
def admin_edit_line(sub: str, sk: str, body: AdminLine, admin: User = Depends(admin_user)):
    admin_ops.update_transaction(admin.email, sub, sk, body.fields, body.rebalance, body.reason)
    return admin_account(sub)


@app.post("/api/admin/users/{sub}/transactions/{sk:path}/delete")
def admin_delete_line(sub: str, sk: str, body: AdminLine, admin: User = Depends(admin_user)):
    admin_ops.delete_transaction(admin.email, sub, sk, body.rebalance, body.reason)
    return admin_account(sub)


@app.get("/api/admin/duplicates")
def admin_duplicates(_: User = Depends(admin_user)):
    """Wallets that look like the same person (same name and birthday, or name and phone): for review, never merged."""
    return {"groups": identity.possible_duplicates()}


class AccountMerge(BaseModel):
    source: str
    target: str
    reason: str


@app.post("/api/admin/merge")
def admin_merge(body: AccountMerge, admin: User = Depends(admin_user)):
    """Move one wallet into another of the same person (balances, points, handles, sign-ins), audited."""
    return {"merged": admin_ops.merge_accounts(admin.email, body.source.strip(), body.target.strip(), body.reason)}


@app.get("/api/admin/transactions")
def admin_transactions(q: str = "", kind: str = "", status: str = "", app: str = "", days: int = 30,
                       _: User = Depends(admin_user)):
    """Every transaction across Lyrpay and the Lyr apps, filtered; each row opens its account to edit or delete it."""
    return admin_ops.all_transactions(q=q, kind=kind, status=status, app=app, days=days)


@app.get("/api/admin/audit")
def admin_audit(_: User = Depends(admin_user)):
    return {"entries": admin_ops.audit_log()}



# ── Cards (Stripe Issuing) ───────────────────────────────────────────────────

def card_call(call, *args, **kwargs):
    """A card provider call: Stripe's or Lithic's errors become the same answers."""
    try:
        return stripe_call(call, *args, **kwargs)
    except lithic_client.LithicError as error:
        raise HTTPException(status_code=502 if not error.definitive else 409, detail=str(error))


@app.get("/api/cards")
def my_cards(user: User = Depends(checked_user)):
    profile = ledger.ensure_profile(user)
    live = cards.open_to(is_admin(user))
    platform = stripe_call(cards.platform) if live else {}
    lithic = cards.provider() == "lithic"
    return {
        "live": live, "country": platform.get("country", ""), "currency": platform.get("currency", ""),
        "eligible": live and profile.get("country") == platform.get("country"),
        "cards": cards.cards_of(user.sub), "waitlisted": bool(profile.get("cardWaitlist")),
        "publishableKey": cards.PUBLISHABLE_KEY, "termsUrl": cards.CARD_TERMS_URL,
        # Lithic shows card details with its own SDK, against its sandbox or live servers
        "provider": cards.provider(), "lithicEnv": ("SANDBOX" if lithic_client.env() == "sandbox" else "PRODUCTION") if lithic else "",
        "test": lithic and lithic_client.env() == "sandbox",
    }


@app.post("/api/cards/waitlist")
def card_waitlist(user: User = Depends(checked_user)):
    ledger.ensure_profile(user)
    ledger.update_profile(user.sub, cardWaitlist=ledger._now())
    return {"waitlisted": True}


@app.post("/api/cards")
def new_card(body: dict, request: Request, user: User = Depends(checked_user)):
    if not cards.open_to(is_admin(user)):
        raise HTTPException(status_code=409, detail="Lyrpay cards aren't available yet. Join the waitlist and we'll email you.")
    details = cards.clean_application(body)
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (request.client.host if request.client else "")
    card = card_call(cards.issue_card, ledger.ensure_profile(user), details, ip, request.headers.get("user-agent", ""))
    return {"card": card}


class CardFreeze(BaseModel):
    frozen: bool


@app.post("/api/cards/{card_id}/freeze")
def freeze_card(card_id: str, body: CardFreeze, user: User = Depends(checked_user)):
    return {"card": card_call(cards.set_frozen, user.sub, card_id, body.frozen)}


class CardReveal(BaseModel):
    nonce: str


@app.post("/api/cards/{card_id}/reveal")
def reveal_card(card_id: str, body: CardReveal, user: User = Depends(checked_user)):
    """An ephemeral key so Stripe.js can show this card's details; only for the card's owner."""
    cards.card_of(user.sub, card_id)
    key = stripe_call(stripe_client.card_ephemeral_key, card_id, body.nonce)
    return {"secret": key["secret"], "version": stripe_client.EPHEMERAL_KEY_VERSION}


@app.post("/api/stripe/issuing")
async def issuing_webhook(request: Request):
    """Stripe Issuing events. Authorization requests are answered in the response, within Stripe's 2 seconds."""
    payload = await request.body()
    secret = cards.webhook_secret()
    if not secret or not cards.verify(payload, request.headers.get("stripe-signature", ""), secret):
        raise HTTPException(status_code=400, detail="Bad signature.")
    event = json.loads(payload)
    answer = cards.handle_event(event)
    if answer is None:
        return {"received": True}
    return JSONResponse(answer, headers={"Stripe-Version": event.get("api_version") or ""})


# ── Cards through Lithic ─────────────────────────────────────────────────────

def lithic_url(path: str) -> str:
    """Where Lithic sends ASA requests and events: the site's own address, which serves the API under /api."""
    return f"{ALLOWED_ORIGINS[0]}{path}"


@app.post("/api/cards/{card_id}/embed")
def card_embed(card_id: str, request: Request, user: User = Depends(checked_user)):
    """A short session for Lithic's SDK to show this card's number, expiry and CVV in Lithic's frames; owner only."""
    item = cards.card_of(user.sub, card_id)
    if item.get("provider") != "lithic":
        raise HTTPException(status_code=409, detail="Show this card's details with Stripe.")
    return {"session": card_call(lithic_client.embed_session, card_id, site_origin(request))}


async def lithic_verified(request: Request, secret_for) -> dict:
    """The JSON body of a signed Lithic request; reads the secret again once if the signature fails (rotation)."""
    payload = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    for attempt in range(2):
        try:
            secret = secret_for()
        except lithic_client.LithicError as error:
            logger.warning("Couldn't read Lithic's signing secret: %s", error)
            secret = None
        if secret and lithic_client.verify(payload, headers, secret):
            return json.loads(payload)
        lithic_client.forget_secrets()
    raise HTTPException(status_code=400, detail="Bad signature.")


@app.post("/api/lithic/asa")
async def lithic_asa(request: Request):
    """Lithic asks whether to approve a card payment; answered within its 6 seconds."""
    return cards.lithic_decision(await lithic_verified(request, lithic_client.asa_secret))


@app.post("/api/lithic/events")
async def lithic_events(request: Request):
    """What happened to card payments afterwards: captures, refunds, reversals, expiries."""
    event = await lithic_verified(request, lambda: lithic_client.events_secret(lithic_url("/api/lithic/events")))
    if event.get("event_type") == "card_transaction.updated" or "events" in (event.get("payload") or event):
        cards.lithic_transaction(event.get("payload") or event)
    return {"received": True}


@app.post("/api/admin/lithic/setup")
def lithic_setup(_: User = Depends(admin_user)):
    """Once per Lithic environment: point ASA and card events at Lyrpay, and switch on request signing."""
    if not lithic_client.keys():
        raise HTTPException(status_code=409, detail="Add the Lithic key to the lyrpay/lithic secret first.")
    result = card_call(lithic_client.enroll, lithic_url("/api/lithic/asa"), lithic_url("/api/lithic/events"))
    card_call(lithic_client.asa_secret)  # Lithic starts signing ASA requests once the secret exists
    return {**result, "env": lithic_client.env()}
