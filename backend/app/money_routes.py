"""Which way to add or withdraw money suits someone best: the same scoring rule for every country and currency.

Every way Lyrpay can move money in or out is described once (kind, speed, cost to the person, where it works, which
currency it settles in). For a person, the ways that are switched on and work where they live are scored and sorted,
so the screen leads with one recommendation and lists the rest below it, each with a one-line reason.

Score (higher is better), each part kept small and readable:
  + LOCAL_RAIL   a method made for the person's own country (Pix in Brazil, BLIK in Poland, a local bank transfer)
  + OWN_CURRENCY the person pays or is paid in their own currency, so their bank adds no conversion fee
  - FX_PENALTY   the money is charged in another currency (usually USD) and their bank converts it, typically 1-3%
  + speed        instant > same day > 1-3 days > slower
  + cost         free to the person > small fee > percentage fee
  + amount fit   bank transfers for larger amounts (a flat bank fee matters less), cards for small ones
  + HISTORY      the person has used it successfully before
Nothing that is switched off, or doesn't work in their country, is listed at all.
"""
from dataclasses import dataclass, field
from decimal import Decimal

LOCAL_RAIL = 25
OWN_CURRENCY = 20
FX_PENALTY = 25
HISTORY = 12
SPEED = {"instant": 15, "minutes": 12, "same_day": 8, "days": 0, "slow": -10}
SPEED_TEXT = {"instant": "Instant", "minutes": "Usually minutes", "same_day": "Same day", "days": "1–3 business days",
              "slow": "3–5 business days"}
COST = {"free": 15, "low": 5, "card": 10}  # card: free to the person, Lyrpay pays the card fee
LARGE_USD = Decimal(200)
SMALL_USD = Decimal(20)

# Countries whose domestic bank transfers into Wise account details are instant or near-instant
FAST_BANK = {
    "GB": "Faster Payments", "AU": "PayID / NPP", "SG": "FAST", "NZ": "local transfer", "HU": "local transfer",
    "TR": "FAST", "RO": "local transfer", "US": "ACH or wire",
}
EUROZONE_INSTANT = "SEPA Instant"


@dataclass
class Route:
    id: str  # what the client acts on: wise_bank, card, paypal, dlocal, stripe_local:<type>, wise_payout, bank_payout
    title: str
    kind: str  # bank, card, wallet, local, crypto, paylater
    provider: str  # shown small: Wise, Stripe, PayPal, dLocal, Plaid
    speed: str
    cost: str
    currency: str = ""  # the currency the money moves in, "" for "yours"
    local: bool = False  # made for the person's country
    detail: str = ""
    score: int = 0
    reasons: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "id": self.id, "title": self.title, "kind": self.kind, "provider": self.provider,
            "speed": SPEED_TEXT[self.speed], "fee": {"free": "No fee", "low": "Small fee", "card": "No Lyrpay fee"}[self.cost],
            "currency": self.currency, "detail": self.detail, "score": self.score, "why": self.reasons[0] if self.reasons else "",
        }


def score(route: Route, *, home: str, wanted: str, usd_amount: Decimal | None, used: set[str]) -> Route:
    """Score one route for a person whose own currency is `home`, adding `wanted` to or from their wallet."""
    total, reasons = 0, []
    if route.local:
        total += LOCAL_RAIL
        reasons.append("Made for where you live")
    moves_in = route.currency or wanted
    if moves_in and moves_in in (home, wanted):
        total += OWN_CURRENCY
        if moves_in == home and route.currency:
            reasons.append(f"In {home}, so your bank adds no conversion fee")
    elif moves_in:
        total -= FX_PENALTY
        reasons.append(f"Charged in {moves_in}: your bank may add a conversion fee")
    total += SPEED[route.speed] + COST[route.cost]
    if route.cost == "free":
        reasons.append("No fee from Lyrpay")
    if usd_amount is not None:
        if route.kind == "bank":
            total += 10 if usd_amount >= LARGE_USD else -25 if usd_amount < SMALL_USD else 0
            if usd_amount >= LARGE_USD:
                reasons.insert(0, "Best for larger amounts: no card fees or limits")
        elif route.kind in ("card", "wallet") and usd_amount < SMALL_USD:
            total += 6
            reasons.insert(0, "Quickest for small amounts")
    if route.id.split(":")[0] in used:
        total += HISTORY
        reasons.append("You've used this before")
    route.score, route.reasons = total, reasons or [SPEED_TEXT[route.speed]]
    return route


def rank(routes: list[Route], *, home: str, wanted: str, usd_amount: Decimal | None = None, used: set[str] | None = None) -> list[dict]:
    scored = [score(r, home=home, wanted=wanted, usd_amount=usd_amount, used=used or set()) for r in routes]
    # Ties: the order the routes were offered in (cheapest providers are offered first)
    ordered = sorted(enumerate(scored), key=lambda pair: (-pair[1].score, pair[0]))
    out = [r.public() for _, r in ordered]
    if out:
        out[0]["recommended"] = True
    return out


def bank_in_currency(country: str, home: str, wanted: str, receivable: set[str]) -> str:
    """Which currency someone should send a bank transfer in: their own when Lyrpay has account details for it, else
    the one they're adding, else EUR in Europe (SEPA), else USD (SWIFT works from almost every bank)."""
    from .topup_methods import SEPA
    for code in (home, wanted):
        if code and code in receivable:
            return code
    if country in SEPA and "EUR" in receivable:
        return "EUR"
    return "USD" if "USD" in receivable else (sorted(receivable)[0] if receivable else "")


def bank_route(country: str, home: str, wanted: str, receivable: set[str]) -> Route | None:
    currency = bank_in_currency(country, home, wanted, receivable)
    if not currency:
        return None
    local = currency == home
    if local and currency == "EUR":
        speed, how = "minutes", EUROZONE_INSTANT if country else "SEPA"
    elif local and country in FAST_BANK:
        speed, how = ("same_day" if country == "US" else "minutes"), FAST_BANK[country]
    elif local:
        speed, how = "same_day", "local transfer"
    else:
        speed, how = "days", "SWIFT international transfer" if currency == "USD" else f"{currency} transfer"
    return Route("wise_bank", f"Bank transfer in {currency}", "bank", "Wise", speed, "free", currency, local,
                 detail=f"From your bank app by {how}. We show the account details and your reference.")


def add_routes(*, country: str, home: str, wanted: str, receivable: set[str], stripe_ways: dict, paypal: bool,
               paypal_currency: str, dlocal: bool, card_on: bool, card_currency: str) -> list[Route]:
    """Every way someone in `country` can add money right now, unscored."""
    routes = []
    bank = bank_route(country, home, wanted, receivable)
    if bank:
        routes.append(bank)
    local_rails = [m for m in stripe_ways.get("local", []) if m["type"] not in ("klarna", "afterpay_clearpay", "affirm", "zip",
                                                                              "amazon_pay", "crypto")]
    for m in local_rails:
        kind = "bank" if any(w in m["type"] for w in ("bank", "debit", "pay_by_bank")) else "local"
        routes.append(Route(f"stripe_local:{m['type']}", m["label"], kind, "Stripe",
                            "days" if "debit" in m["type"] or m["type"] in ("us_bank_account", "multibanco") else "instant",
                            "card", m["currency"] or "", True, detail="Pay in your bank or wallet app at checkout."))
    if dlocal:
        routes.append(Route("dlocal", "Local payment methods", "local", "dLocal", "instant", "card", "", True,
                            detail="Pix, OXXO, Boleto, PSE, local cards, bank transfer or cash."))
    if card_on:
        wallets = [w for w in stripe_ways.get("cards", [])[1:]]
        routes.append(Route("card", "Debit or credit card", "card", "Stripe", "instant", "card", card_currency,
                            detail="Visa, Mastercard, UnionPay and more" + (f", or {', '.join(wallets)}" if wallets else "") + "."))
    if paypal:
        routes.append(Route("paypal", "PayPal", "wallet", "PayPal", "instant", "card", paypal_currency,
                            detail="Pay from your PayPal balance, bank or card."))
    for m in stripe_ways.get("local", []):
        if m["type"] == "crypto":
            routes.append(Route("stripe_local:crypto", "Crypto (USDC stablecoin)", "crypto", "Stripe", "minutes", "card", "USD",
                                detail="Pay with USDC from a crypto wallet at checkout."))
        elif m["type"] in ("klarna", "afterpay_clearpay", "affirm", "zip"):
            routes.append(Route(f"stripe_local:{m['type']}", f"{m['label']} (pay later)", "paylater", "Stripe", "instant",
                                "card", m["currency"] or "", detail="Split it into instalments at checkout."))
    return routes


def withdraw_routes(*, country: str, home: str, wise_on: bool, wise_open: bool, wise_source: str,
                    main: dict | None) -> list[Route]:
    """Every way someone can take money out right now, unscored. main: /api/payouts' Stripe or Plaid rail."""
    routes = []
    if wise_on and home and wise_open:
        fast = home == "EUR" or country in FAST_BANK
        routes.append(Route("wise_payout", f"To your bank in {home}", "bank", "Wise", "same_day" if fast else "days", "low",
                            home, True, detail="Wise pays your local bank account. Its fee is shown before you confirm."))
    if wise_on and (not home or home != wise_source or not wise_open):
        routes.append(Route("wise_payout", f"To any bank in {wise_source}", "bank", "Wise", "days", "low", wise_source,
                            detail="By SWIFT to banks in most countries. Its fee is shown before you confirm."))
    if main and main.get("status") != "unavailable":
        provider = "Plaid" if main.get("provider") == "plaid" else "Stripe"
        routes.append(Route("bank_payout", f"To your bank in {main['currency']}", "bank", provider, "days", "free",
                            main["currency"], country == "US", detail="ACH to a US bank account." if provider == "Plaid"
                            else "Stripe pays out to your bank in about 2 business days."))
    return routes
