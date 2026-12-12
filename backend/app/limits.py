"""Rate limits, counted in the lyrpay-rate-limits table Lyrbot uses (one item per key per hour or day, expiring).

Three are applied (main.py):
- texts sent for mobile sign-up and password resets: no sign-in is needed, so they're capped per visitor and
  site-wide, which stops anyone using Lyrpay to pump paid texts to numbers of their choosing;
- texts sent for verifying a mobile number (KYC), per person;
- requests that change something (move money, add a card, ...) per person, so a stolen sign-in or a script can't
  hammer the money endpoints. The admin isn't limited.

When the table isn't set (tests, local runs) or can't be reached, nothing is limited: a fault here must never stop
payments.
"""
import logging
import os
import time
from datetime import datetime, timezone

import boto3
from fastapi import HTTPException

logger = logging.getLogger("lyrpay")

TABLE = os.getenv("LYRBOT_LIMITS_TABLE", "")

SIGNUP_TEXTS_PER_VISITOR_HOUR = 5
SIGNUP_TEXTS_PER_DAY = 300
SIGNUP_CHECKS_PER_VISITOR_HOUR = 10
KYC_TEXTS_PER_PERSON_HOUR = 5
CHANGES_PER_PERSON_HOUR = 120

_table = None


def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE)
    return _table


def count(key: str, period: str = "hour") -> int:
    """Counts one use of `key` in the current hour or day (UTC) and returns the running total; 0 when not counted."""
    if not TABLE:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    try:
        result = table().update_item(
            Key={"pk": f"limit#{key}", "sk": now[:10] if period == "day" else now[:13]},
            UpdateExpression="ADD hits :one SET expiresAt = :expires",
            ExpressionAttributeValues={":one": 1, ":expires": int(time.time()) + (26 if period == "day" else 2) * 3600},
            ReturnValues="UPDATED_NEW",
        )
        return int(result["Attributes"]["hits"])
    except Exception:
        logger.exception("Rate limit count for %s failed; letting the request through", key)
        return 0


def check(key: str, most: int, message: str, period: str = "hour") -> None:
    """Refuses with 429 once `key` has been used more than `most` times this hour (or day)."""
    if count(key, period) > most:
        logger.warning("Rate limit hit: %s (%d per %s)", key, most, period)
        raise HTTPException(status_code=429, detail=message)


def signup(action: str, visitor: str) -> None:
    """Mobile sign-up relay: "send" texts a code; "register" and "reset" check one, so they're capped too, against
    guessing codes."""
    if action == "send":
        message = "Too many codes have been sent. Please wait a while and try again."
        check(f"signup-text#{visitor}", SIGNUP_TEXTS_PER_VISITOR_HOUR, message)
        check("signup-text#all", SIGNUP_TEXTS_PER_DAY, message, "day")
    else:
        check(f"signup-{action}#{visitor}", SIGNUP_CHECKS_PER_VISITOR_HOUR, "Too many tries. Please wait a while and try again.")


def kyc_text(sub: str) -> None:
    check(f"kyc-text#{sub}", KYC_TEXTS_PER_PERSON_HOUR, "Too many codes have been sent. Please wait an hour and try again.")


def change(sub: str) -> None:
    check(f"change#{sub}", CHANGES_PER_PERSON_HOUR, "That's a lot of activity in a short time. Please wait a while and try again.")
