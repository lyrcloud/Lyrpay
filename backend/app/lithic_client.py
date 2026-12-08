"""Lyrpay cards through Lithic (docs.lithic.com), the card issuer used when Stripe Issuing isn't available.

The key comes from the lyrpay/lithic secret, JSON {"api_key", "env"} with env "sandbox" or "live"
(LITHIC_API_KEY and LITHIC_ENV locally). Lithic asks Lyrpay to approve every card payment (Auth Stream Access, ASA)
and reports what happens to it afterwards (event webhooks). Both are signed the same way, each with its own secret,
which this reads from Lithic with the API key, so only the key needs storing."""
import base64
import hashlib
import hmac
import json
import logging
import os
import time

import boto3
import httpx

SECRET_ID = os.getenv("LITHIC_SECRET_ID", "lyrpay/lithic")
HOSTS = {"sandbox": "https://sandbox.lithic.com", "live": "https://api.lithic.com"}
KEYS_FOR = 300
SIGNATURE_TOLERANCE_SECONDS = 300
# Card states in Lithic, and the names Lyrpay's card records (and the web app) already use from Stripe
STATUS = {"OPEN": "active", "PAUSED": "inactive", "CLOSED": "canceled"}

logger = logging.getLogger("lyrpay")
_keys: tuple[float, dict | None] | None = None
_secrets: dict[str, bytes] = {}


class LithicError(Exception):
    def __init__(self, message: str, definitive: bool):
        super().__init__(message)
        self.definitive = definitive


def keys() -> dict | None:
    """{"api_key", "env"}, or None while Lithic isn't set up. Read again every few minutes."""
    global _keys
    if _keys and time.monotonic() - _keys[0] < KEYS_FOR:
        return _keys[1]
    found = None
    if os.getenv("LITHIC_API_KEY"):
        found = {"api_key": os.getenv("LITHIC_API_KEY"), "env": os.getenv("LITHIC_ENV", "sandbox")}
    else:
        try:
            found = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=SECRET_ID)["SecretString"])
        except Exception:
            found = None
    key = str((found or {}).get("api_key", ""))
    # A placeholder left in the secret ("PASTE_KEY") counts as no key, so cards don't switch to a Lithic that refuses
    if not found or len(key) < 8 or any(w in key.upper() for w in ("PASTE", "_HERE", "YOUR_")) or found.get("env") not in HOSTS:
        found = None
    _keys = (time.monotonic(), found)
    return found


def env() -> str:
    found = keys()
    return found["env"] if found else ""


def _request(method: str, path: str, body: dict | None = None, idempotency_key: str | None = None) -> dict:
    found = keys()
    if not found:
        raise LithicError("Cards aren't switched on yet.", definitive=True)
    headers = {"Authorization": found["api_key"]}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        response = httpx.request(method, f"{HOSTS[found['env']]}{path}", json=body, headers=headers, timeout=20)
        data = response.json() if response.content else {}
    except (httpx.HTTPError, ValueError):
        raise LithicError("Lithic didn't answer in time.", definitive=False)
    if response.status_code >= 400:
        message = data.get("message") if isinstance(data, dict) else ""
        raise LithicError(message or "Lithic declined the request.",
                          definitive=response.status_code < 500 and response.status_code != 429)
    return data


def create_card(user_sub: str, name: str) -> dict:
    """A virtual card for this Lyrpay account. Spending limits are Lyrpay's own: every payment is approved by ASA
    against the person's balance, so the card itself has none."""
    return _request("POST", "/v1/cards", {
        "type": "VIRTUAL", "state": "OPEN", "memo": f"Lyrpay · {name}"[:80], "tags": {"user": user_sub},
    }, idempotency_key=f"lyrpay-card-{user_sub}-{int(time.time() // 3600)}")


def set_state(card_token: str, state: str) -> dict:
    """OPEN or PAUSED (frozen). CLOSED is final."""
    return _request("PATCH", f"/v1/cards/{card_token}", {"state": state})


def embed_session(card_token: str, origin: str) -> str:
    """A session, at most 10 minutes long, for the lithic-embed SDK to show this card's details in Lithic's frames."""
    return _request("POST", f"/v1/cards/{card_token}/embed", {
        "type": "CARD_EMBED", "target_origin": origin, "expiration": int(time.time()) + 300,
    })["session"]


# ── Setup (once per environment, by an admin) ─────────────────────────────────

def enroll(asa_url: str, events_url: str) -> dict:
    """Point ASA and the card transaction events at Lyrpay. Safe to repeat: an existing subscription is reused."""
    asa = _request("POST", "/v1/responder_endpoints", {"type": "AUTH_STREAM_ACCESS", "url": asa_url})
    subscription = next((s for s in _request("GET", "/v1/event_subscriptions").get("data", []) if s.get("url") == events_url), None)
    if not subscription:
        subscription = _request("POST", "/v1/event_subscriptions", {
            "url": events_url, "description": "Lyrpay card transactions", "event_types": ["card_transaction.updated"],
        })
    return {"asa": asa, "events": subscription.get("token")}


def _whsec(value: str) -> bytes:
    return base64.b64decode(value.removeprefix("whsec_"))


def asa_secret() -> bytes:
    if "asa" not in _secrets:
        _secrets["asa"] = _whsec(_request("GET", "/v1/auth_stream/secret")["secret"])
    return _secrets["asa"]


def events_secret(events_url: str) -> bytes | None:
    if "events" not in _secrets:
        subscription = next((s for s in _request("GET", "/v1/event_subscriptions").get("data", [])
                             if s.get("url") == events_url), None)
        if not subscription:
            return None
        found = _request("GET", f"/v1/event_subscriptions/{subscription['token']}/secret")
        # The API answers {"secret": ...}; older docs show {"key": ...}
        _secrets["events"] = _whsec(found.get("secret") or found["key"])
    return _secrets["events"]


def forget_secrets():
    """After a signature fails: the secret may have been rotated, so read it again next time."""
    _secrets.clear()


def verify(payload: bytes, headers: dict, secret: bytes, now: float | None = None) -> bool:
    """Lithic's signature: webhook-signature holds space-separated "v1,<base64 HMAC-SHA256 of id.timestamp.body>"."""
    event_id, stamp = headers.get("webhook-id", ""), headers.get("webhook-timestamp", "")
    try:
        if abs((now or time.time()) - int(stamp)) > SIGNATURE_TOLERANCE_SECONDS:
            return False
    except ValueError:
        return False
    expected = base64.b64encode(hmac.new(secret, f"{event_id}.{stamp}.".encode() + payload, hashlib.sha256).digest()).decode()
    given = [s.split(",", 1)[1] for s in headers.get("webhook-signature", "").split() if s.startswith("v1,")]
    return any(hmac.compare_digest(expected, s) for s in given)
