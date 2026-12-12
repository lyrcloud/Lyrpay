"""Which ways to pay a top-up work for someone, by their country: the same rule for every country.

Checkout already offers every method switched on in the Stripe Dashboard that fits the payer (stripe_client.py,
create_checkout), so this only tells people beforehand what they'll find there. Methods come from Stripe's
country and currency table for a US Stripe account (docs.stripe.com/payments/payment-methods/payment-method-support)
and are shown only once the Dashboard has them switched on.
"""
import logging
import time
from decimal import Decimal

from . import stripe_client

EU = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT",
    "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
}
SEPA = EU | {"IS", "LI", "NO", "CH", "GB", "MC", "SM", "AD", "VA", "GI"}
KLARNA = {
    "AU", "AT", "BE", "CA", "HR", "CY", "DK", "EE", "FI", "FR", "DE", "GR", "IE", "IT", "LV", "LT", "LU", "MT", "NL",
    "NZ", "NO", "PL", "RO", "SK", "SI", "ES", "SE", "CH", "GB", "US",
}
EVERYWHERE = None

# Stripe payment method type: (label, customer countries or EVERYWHERE, the one currency it takes or None for any)
LOCAL = {
    "us_bank_account": ("US bank account (ACH)", {"US"}, "USD"),
    "cashapp": ("Cash App Pay", {"US"}, "USD"),
    # Pay later: Klarna, Afterpay, Affirm and Zip take the payer's own currency where they work
    "klarna": ("Klarna", KLARNA, None),
    "afterpay_clearpay": ("Afterpay / Clearpay", {"AU", "CA", "NZ", "GB", "US"}, None),
    "affirm": ("Affirm", {"CA", "US"}, None),
    "zip": ("Zip", {"AU", "US"}, None),
    "amazon_pay": ("Amazon Pay", EVERYWHERE, "USD"),
    "crypto": ("Stablecoins (USDC)", EVERYWHERE, "USD"),
    "acss_debit": ("Canadian bank debit", {"CA"}, "CAD"),
    "sepa_debit": ("SEPA bank debit", SEPA, "EUR"),
    "ideal": ("iDEAL | Wero", {"NL"}, "EUR"),
    "bancontact": ("Bancontact", {"BE"}, "EUR"),
    "eps": ("EPS", {"AT"}, "EUR"),
    "p24": ("Przelewy24", {"PL"}, None),  # EUR or PLN
    "blik": ("BLIK", {"PL"}, "PLN"),
    "mb_way": ("MB WAY", {"PT"}, "EUR"),
    "multibanco": ("Multibanco", {"PT"}, "EUR"),
    "pay_by_bank": ("Pay by Bank", {"GB", "IE", "FI"}, None),  # GBP or EUR
    "upi": ("UPI", {"IN"}, "INR"),
    "pix": ("Pix", {"BR"}, "BRL"),
    # Stripe offers Alipay and WeChat Pay to customers in mainland China only
    "alipay": ("Alipay", {"CN"}, None),
    "wechat_pay": ("WeChat Pay", {"CN"}, None),
}
# Methods that take a few currencies on a US Stripe account: the wallet's own when it's one of them, else US dollars
ACCEPTS = {"alipay": {"CNY", "USD"}, "wechat_pay": {"CNY", "USD"}}
# The most one payment can be, in the currency the method charges
MAXIMUM = {"upi": Decimal("100000")}  # INR
CARD = "cards (Visa, Mastercard, UnionPay and more)"
# Wallets Checkout offers on top of cards, each only once it's switched on in the Stripe Dashboard
WALLETS = {"apple_pay": "Apple Pay", "google_pay": "Google Pay", "link": "Link"}
CARDS = [CARD, *WALLETS.values()]  # what's claimed when Stripe won't say what's switched on

logger = logging.getLogger("lyrpay")

KEEP_FOR = 600
_enabled: set | None = None
_enabled_read = float("-inf")  # never read; not 0.0, as monotonic() counts from boot and can be under KEEP_FOR


def enabled() -> set | None:
    """Payment method types switched on in the Stripe Dashboard (the default configuration), read every 10 minutes.
    None when Stripe won't say, e.g. a restricted key without Payment Method Configurations read."""
    global _enabled, _enabled_read
    if time.monotonic() - _enabled_read > KEEP_FOR:
        _enabled_read = time.monotonic()
        try:
            configs = stripe_client.payment_method_configurations()
            # Apps installed on the account (and Connect platforms) add their own "Default" configurations; Checkout
            # uses the account's own, the one no application made
            own = [c for c in configs if not c.get("application")] or configs
            default = next((c for c in own if c.get("is_default")), own[0] if own else None)
            if default is not None:
                _enabled = {
                    kind for kind in (*LOCAL, *WALLETS)
                    if (default.get(kind) or {}).get("available")
                    and ((default.get(kind) or {}).get("display_preference") or {}).get("value") == "on"
                }
                logger.info("Top-up methods switched on in Stripe: %s", sorted(_enabled))
        except stripe_client.StripeError as error:
            # Usually the restricted key lacks "Payment Method Configurations: Read". Keep what was read before
            logger.warning("Stripe wouldn't list payment method settings: %s", error)
    return _enabled


def charged_in(kind: str, wanted: str) -> str:
    """The currency a top-up paid with `kind` is charged in, for a wallet in `wanted`. "" when the method takes the
    payer's own currency and Checkout decides (pay later, Przelewy24, Pay by Bank)."""
    if kind in ACCEPTS:
        return wanted if wanted in ACCEPTS[kind] else "USD"
    return (LOCAL[kind][2] or "") if kind in LOCAL else ""


def for_country(country: str, wanted: str = "") -> dict:
    """What someone in `country` (ISO code, may be empty) can pay a top-up with: cards always, plus local methods.
    wanted: the wallet currency being topped up, for the currency each method charges in."""
    country = (country or "").upper()
    wanted = (wanted or "").upper()
    known = enabled()
    on = known or set()
    local = [
        {"type": kind, "label": label, "currency": charged_in(kind, wanted)}
        for kind, (label, countries, _) in LOCAL.items()
        if kind in on and (countries is EVERYWHERE or country in countries)
    ]
    # Local methods for this country first, the ones open to everyone after
    local.sort(key=lambda m: LOCAL[m["type"]][1] is EVERYWHERE)
    return {
        "country": country,
        "cards": CARDS if known is None else [CARD, *(label for kind, label in WALLETS.items() if kind in on)],
        "local": local,
        # Stripe has nothing local switched on for this country: internationally enabled cards are the way to pay.
        # Not claimed when Stripe wouldn't say what's switched on
        "cardsOnly": known is not None and bool(country) and not any(LOCAL[m["type"]][1] is not EVERYWHERE for m in local),
    }
