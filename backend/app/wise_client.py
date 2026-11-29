"""Withdrawals through Wise: Lyrpay's Wise Business account pays people's bank accounts in their own currency.

Keys come from the lyrpay/wise secret, JSON {"token", "env", "source", "private_key"}: a personal API token (Wise >
Settings > API tokens, with 2-step verification on), env "sandbox" or "live", source the Wise balance currency payouts
are paid from (default USD), and private_key (PEM, optional) when Wise asks for payouts to be signed (strong customer
authentication: the matching public key is added next to the token in Wise)."""
import base64
import json
import logging
import os
import re
import time
import uuid
from decimal import Decimal

import boto3
import httpx

SECRET_ID = os.getenv("WISE_SECRET_ID", "lyrpay/wise")
HOSTS = {"sandbox": "https://api.wise-sandbox.com", "live": "https://api.wise.com"}
KEYS_FOR = 300  # the secret is read again every few minutes, so a change needs no redeploy

# Transfer states (docs.wise.com, "Transfer statuses"): sent, or never going to arrive (the money goes back on the balance)
SENT = {"outgoing_payment_sent"}
FAILED = {"cancelled", "funds_refunded", "bounced_back", "charged_back"}

logger = logging.getLogger("lyrpay")

_keys: dict | None = None
_keys_read = 0.0
_profile: tuple[tuple, int] | None = None  # (keys fingerprint, business profile id)


class WiseError(RuntimeError):
    """definitive: Wise answered and refused (4xx). Otherwise the outcome is unknown and the call may have worked."""

    def __init__(self, message: str, definitive: bool, code: str = ""):
        super().__init__(message)
        self.definitive = definitive
        self.code = code


def keys() -> dict | None:
    global _keys, _keys_read
    if _keys is None or time.monotonic() - _keys_read > KEYS_FOR:
        _keys_read = time.monotonic()
        if os.getenv("WISE_TOKEN"):
            _keys = {"token": os.environ["WISE_TOKEN"], "env": os.getenv("WISE_ENV", "sandbox"),
                     "source": os.getenv("WISE_SOURCE", "USD"), "private_key": os.getenv("WISE_PRIVATE_KEY", "")}
        else:
            try:
                _keys = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=SECRET_ID)["SecretString"])
            except Exception:
                pass  # keep the keys already read; with none yet, look again next time
    token = str((_keys or {}).get("token") or "")
    # An example's placeholder (NEW_TOKEN_HERE) counts as no token
    if not _keys or len(token) < 8 or "_HERE" in token.upper() or "PASTE" in token.upper() or _keys.get("env") not in HOSTS:
        return None
    return _keys


def env() -> str:
    """'live', 'sandbox', or '' while Wise isn't set up."""
    found = keys()
    return found["env"] if found else ""


def admins_only() -> bool:
    return bool((keys() or {}).get("admins_only"))


def source() -> str:
    found = keys() or {}
    return (found.get("source") or "USD").upper()


def _sign(found: dict, one_time_token: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_private_key(found["private_key"].encode(), password=None)
    return base64.b64encode(key.sign(one_time_token.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()


def _request(method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict | list:
    found = keys()
    if not found:
        raise WiseError("Wise withdrawals aren't switched on yet.", definitive=True)
    headers = {"Authorization": f"Bearer {found['token']}", "Accept-Minor-Version": "1"}
    url = f"{HOSTS[found['env']]}{path}"
    try:
        response = httpx.request(method, url, json=body, params=params, headers=headers, timeout=25)
        # Strong customer authentication: Wise asks for its one-time token back, signed with our private key
        if response.status_code == 403 and response.headers.get("x-2fa-approval"):
            token = response.headers["x-2fa-approval"]
            if not found.get("private_key"):
                logger.warning("Wise wants %s %s signed: add private_key to %s and its public key in Wise", method, path, SECRET_ID)
                raise WiseError("Wise needs this payout approved. Lyrpay is on it.", definitive=False, code="sca")
            headers.update({"x-2fa-approval": token, "X-Signature": _sign(found, token)})
            response = httpx.request(method, url, json=body, params=params, headers=headers, timeout=25)
        data = response.json() if response.content else {}
    except (httpx.HTTPError, ValueError):
        raise WiseError("Wise didn't answer in time.", definitive=False)
    if response.status_code == 401:
        logger.warning("Wise refused the token in %s", SECRET_ID)
        raise WiseError("Wise withdrawals aren't switched on yet.", definitive=True, code="unauthorized")
    if response.status_code >= 400:
        raise WiseError(_message(data), definitive=response.status_code < 500, code=_code(data))
    return data


def _errors(data) -> list:
    if isinstance(data, dict):
        return data.get("errors") or ([data] if data.get("message") or data.get("error") else [])
    return []


def _message(data) -> str:
    errors = _errors(data)
    if errors:
        first = errors[0]
        return first.get("message") or first.get("error_description") or first.get("error") or "Wise refused the request."
    return "Wise refused the request."


def _code(data) -> str:
    errors = _errors(data)
    return (errors[0].get("code") or errors[0].get("error") or "") if errors else ""


def profile_id() -> int:
    """Lyrpay's Wise business profile (the token's personal profile if it has no business one)."""
    global _profile
    found = keys()
    fingerprint = (found or {}).get("token"), (found or {}).get("env")
    if _profile and _profile[0] == fingerprint:
        return _profile[1]
    profiles = _request("GET", "/v2/profiles")
    if not profiles:
        raise WiseError("The Wise account has no profile.", definitive=True)
    chosen = next((p for p in profiles if p.get("type", "").upper() == "BUSINESS"), profiles[0])
    _profile = (fingerprint, chosen["id"])
    return chosen["id"]


def requirements(currency: str, amount: Decimal, details: dict | None = None) -> list:
    """The bank details Wise needs for a payout in `currency`: one entry per kind of account (IBAN, sort code, ...),
    each with its form fields. details: what's filled in so far, for fields that change the rest of the form."""
    params = {"source": source(), "target": currency.upper(), "sourceAmount": str(max(amount, Decimal(100)))}
    if details:
        return _request("POST", "/v1/account-requirements", details, params=params)
    return _request("GET", "/v1/account-requirements", params=params)


def nest(flat: dict) -> dict:
    """Wise form keys are dotted paths ("address.city"); its API wants them nested."""
    nested: dict = {}
    for key, value in flat.items():
        if value in ("", None):
            continue
        node = nested
        *parents, last = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[last] = value
    return nested


def create_recipient(*, currency: str, kind: str, holder: str, details: dict) -> dict:
    return _request("POST", "/v1/accounts", {
        "profile": profile_id(), "currency": currency.upper(), "type": kind, "accountHolderName": holder,
        "ownedByCustomer": False, "details": details,
    })


# Some currencies Wise lists in general aren't open to Lyrpay's business account (BDT, for one: Wise answers
# error.route.not.supported). Each currency is asked about by a quote with no recipient: an open one is remembered
# for a day, a closed one for an hour, so a route Wise switches on shows up soon.
ROUTE_NOT_SUPPORTED = "error.route.not.supported"
ROUTE_KEEP_FOR = 86400
ROUTE_CLOSED_FOR = 3600
_routes: dict[str, tuple[bool, float]] = {}


def route_message(target: str) -> str:
    return (f"Wise can't pay out in {target.upper()} from Lyrpay yet. Withdraw in {source()} instead: Wise sends it "
            f"to banks in most countries, including by SWIFT.")


def route_open(target: str) -> bool:
    """Whether Wise will send this currency from Lyrpay's account. Unknown (Wise didn't answer) counts as open."""
    target = target.upper()
    if target == source():
        return True
    known = _routes.get(target)
    if known and time.monotonic() - known[1] < (ROUTE_KEEP_FOR if known[0] else ROUTE_CLOSED_FOR):
        return known[0]
    try:
        _request("POST", f"/v3/profiles/{profile_id()}/quotes",
                 {"sourceCurrency": source(), "targetCurrency": target, "sourceAmount": 100})
        _routes[target] = (True, time.monotonic())
    except WiseError as error:
        if error.code != ROUTE_NOT_SUPPORTED:
            return True
        _routes[target] = (False, time.monotonic())
    return _routes[target][0]


def quote(*, target: str, source_amount: Decimal, recipient: int | None = None) -> dict:
    """What a payout costs: Wise's fee comes out of source_amount (in the source currency) and the rest arrives.
    Returns {id, fee, receive, rate} for a payout from the Wise balance."""
    body = {"sourceCurrency": source(), "targetCurrency": target.upper(), "sourceAmount": float(source_amount)}
    if recipient:
        body["targetAccount"] = recipient
    try:
        found = _request("POST", f"/v3/profiles/{profile_id()}/quotes", body)
    except WiseError as error:
        if error.code == ROUTE_NOT_SUPPORTED:
            _routes[target.upper()] = (False, time.monotonic())
            raise WiseError(route_message(target), definitive=True, code=ROUTE_NOT_SUPPORTED)
        raise
    balance = [o for o in found.get("paymentOptions", []) if o.get("payIn") == "BALANCE"]
    options = [o for o in balance if not o.get("disabled")]
    option = next((o for o in options if o.get("payOut") == found.get("payOut")), options[0] if options else None)
    if not option:
        # Say why: Wise's own reason for the balance option (too small for the fee, or Lyrpay's Wise balance is short)
        why = next((((o.get("disabledReason") or {}).get("message") or "") for o in balance if o.get("payOut") == found.get("payOut")),
                   ((balance[0].get("disabledReason") or {}).get("message") or "") if balance else "")
        if re.search(r"don't have (any|enough)", why, re.IGNORECASE):
            logger.warning("Lyrpay's Wise balance can't cover a %s %s payout: fund the Wise %s balance (%s)",
                           source_amount, target.upper(), source(), why)
            raise WiseError("Wise payouts are paused while Lyrpay adds funds to its Wise account. Your money stays on "
                            "your balance; try again later or withdraw in USD to your bank.", definitive=True, code="unfunded")
        raise WiseError(why or f"Wise can't send {target.upper()} right now.", definitive=True, code="disabled")
    return {"id": found["id"], "fee": Decimal(str(option["fee"]["total"])), "receive": Decimal(str(option["targetAmount"])),
            "rate": Decimal(str(found.get("rate", 1))), "warning": (found.get("notices") or [{}])[0].get("text", "")}


def transaction_id(reference: str) -> str:
    """Wise de-duplicates transfers by customerTransactionId (a UUID): the same withdrawal always gets the same one."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"lyrpay-withdrawal:{reference}"))


def create_transfer(*, recipient: int, quote_id: str, reference: str) -> dict:
    return _request("POST", "/v1/transfers", {
        "targetAccount": recipient, "quoteUuid": quote_id, "customerTransactionId": transaction_id(reference),
        "details": {"reference": "Lyrpay"},
    })


def fund(transfer_id: int) -> dict:
    """Pay a transfer from the Wise balance. Until then it waits as incoming_payment_waiting."""
    return _request("POST", f"/v3/profiles/{profile_id()}/transfers/{transfer_id}/payments", {"type": "BALANCE"})


def get_transfer(transfer_id: int) -> dict:
    return _request("GET", f"/v1/transfers/{transfer_id}")


def cancel(transfer_id: int) -> dict:
    return _request("PUT", f"/v1/transfers/{transfer_id}/cancel")


# --- Adding money by bank transfer: people pay Lyrpay's own Wise account details with their personal reference ---

DETAILS_KEEP_FOR = 3600
_details: tuple[float, list] | None = None


def _detail_rows(option: dict) -> list[dict]:
    """[{label, value}] from one receive option of Wise's account details (local or international/SWIFT)."""
    rows = []
    for item in option.get("details") or option.get("fields") or []:
        if item.get("hidden"):
            continue
        label = item.get("title") or item.get("label") or item.get("type") or ""
        value = item.get("body") or item.get("value") or ""
        if isinstance(value, dict):
            value = value.get("text") or value.get("value") or ""
        if label and value:
            rows.append({"label": str(label), "value": str(value), "type": str(item.get("type") or "")})
    return rows


def account_details() -> list[dict]:
    """Lyrpay's receiving bank details on Wise, one entry per currency that has them open:
    [{currency, title, options: [{type: LOCAL|INTERNATIONAL, title, rows: [{label, value, type}]}]}]. Read once an hour."""
    global _details
    if _details and time.monotonic() - _details[0] < DETAILS_KEEP_FOR:
        return _details[1]
    found = _request("GET", f"/v1/profiles/{profile_id()}/account-details")
    out = []
    for entry in found if isinstance(found, list) else []:
        if str(entry.get("status") or "ACTIVE").upper() != "ACTIVE" or entry.get("deprecated"):
            continue
        currency = entry.get("currency")
        code = (currency.get("code") if isinstance(currency, dict) else currency) or ""
        options = []
        for option in entry.get("receiveOptions") or []:
            rows = _detail_rows(option)
            if rows:
                kind = str(option.get("type") or "LOCAL").upper()
                options.append({"type": kind, "title": option.get("title") or ("SWIFT / international" if kind != "LOCAL" else "Local transfer"),
                                "rows": rows})
        if code and options:
            # Local details first: cheaper and faster for the sender than SWIFT
            options.sort(key=lambda o: o["type"] != "LOCAL")
            out.append({"currency": code.upper(), "title": entry.get("title") or "", "options": options})
    _details = (time.monotonic(), out)
    return out


def receive_currencies() -> set[str]:
    """Currencies people can send to Lyrpay by bank transfer. Empty while Wise is off or doesn't answer."""
    if not keys():
        return set()
    try:
        return {entry["currency"] for entry in account_details()}
    except WiseError as error:
        logger.warning("Wise wouldn't list Lyrpay's account details: %s", error)
        return set()


def balances() -> list[dict]:
    """Lyrpay's Wise balances: [{id, currency}]."""
    found = _request("GET", f"/v4/profiles/{profile_id()}/balances", params={"types": "STANDARD"})
    return [{"id": b["id"], "currency": str(b.get("currency") or (b.get("amount") or {}).get("currency") or "").upper()}
            for b in (found if isinstance(found, list) else []) if b.get("id")]


def deposits(balance_id: int, currency: str, since: str, until: str) -> list[dict]:
    """Bank transfers received into one Wise balance between two ISO times:
    [{id, amount, currency, reference, sender, at}]. Only deposits: conversions, refunds and Lyrpay's own moves are left out."""
    found = _request("GET", f"/v1/profiles/{profile_id()}/balance-statements/{balance_id}/statement.json",
                     params={"currency": currency, "intervalStart": since, "intervalEnd": until, "type": "COMPACT"})
    out = []
    for tx in (found or {}).get("transactions") or []:
        details = tx.get("details") or {}
        amount = tx.get("amount") or {}
        if tx.get("type") != "CREDIT" or str(details.get("type") or "").upper() != "DEPOSIT" or not tx.get("referenceNumber"):
            continue
        out.append({
            "id": str(tx["referenceNumber"]), "amount": Decimal(str(amount.get("value", "0"))),
            "currency": str(amount.get("currency") or currency).upper(),
            "reference": " ".join(str(details.get(k) or "") for k in ("paymentReference", "description")),
            "sender": str(details.get("senderName") or ""), "at": str(tx.get("date") or ""),
        })
    return out
