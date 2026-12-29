import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from app.auth import User

# One table:
#   USER#<sub>   PROFILE          name, email, phone, currency, country, payoutAccount (Stripe Connect)
#   USER#<sub>   BAL#<CUR>        amount (major units, Decimal)
#   USER#<sub>   TX#<iso>#<id>    one line of the statement
#   HANDLE#<email|phone>  HANDLE  sub, so people can be paid by email or number
#   TOPUP#<session>       TOPUP   marks a Stripe payment as credited, once
#   TOPUP#<session>       PENDING a bank payment Stripe hasn't received yet: tx (the sk of its pending statement line)
#   OPTOUT#<email>        OPTOUT  unsubscribed from Lyrpay emails
#   UPDATE#<campaign>     <email> an announcement email sent (or being sent) to that address, once
#   GIFT#<code>           GIFT    a gift card: amount, currency, status (active, redeemed, cancelled), who bought it
#   USER#<sub>   GIFTSENT#<iso>#<code>  points to a gift card the person bought
#   COUPON#<code>         COUPON  a promo code made by the admin; COUPON#<code> USED#<sub> marks a person's one use
#   REF#<code>            REF     sub, so a referral link finds who shared it
#   PAYPAL#<order id>     ORDER   a PayPal top-up order: sub, credit currency/amount, charge currency/value, coupon, env, capture
#   SETTINGS              REWARDS referral bonuses and the business conversion fee, set by the admin
# A profile can also carry referralCode, referredBy (sub), referralRewarded, and business (an application and its review),
# payoutAccount (Stripe Connect) or bank (Plaid: access token, account id, label, env) with bankLink (a Link in progress),
# and wiseRecipients {currency: {id, label, env}}: bank accounts saved with Wise for withdrawals in that currency.
# Pending withdrawals and bank top-ups also carry queue="withdraw" or queue="topup", which puts them (and only them)
# in the sparse "pending" index, so the scheduled sweep finds them without scanning the table.
TABLE_NAME = os.getenv("LEDGER_TABLE", "lyrpay-ledger")

_table = None


class InsufficientFunds(Exception):
    pass


class AlreadyApplied(Exception):
    pass


def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE_NAME)
    return _table


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _tx_item(sub: str, kind: str, currency: str, amount: Decimal, **details) -> dict:
    at = _now()
    tx_id = uuid.uuid4().hex[:16]
    return {
        "pk": f"USER#{sub}", "sk": f"TX#{at}#{tx_id}", "id": tx_id, "at": at,
        "kind": kind, "currency": currency, "amount": amount,
        **{k: v for k, v in details.items() if v not in (None, "")},
    }


def _credit(sub: str, currency: str, amount: Decimal) -> dict:
    return {"Update": {
        "TableName": TABLE_NAME, "Key": {"pk": f"USER#{sub}", "sk": f"BAL#{currency}"},
        "UpdateExpression": "ADD amount :a SET currency = :c",
        "ExpressionAttributeValues": {":a": amount, ":c": currency},
    }}


def _debit(sub: str, currency: str, amount: Decimal) -> dict:
    return {"Update": {
        "TableName": TABLE_NAME, "Key": {"pk": f"USER#{sub}", "sk": f"BAL#{currency}"},
        "UpdateExpression": "SET amount = amount - :a",
        "ConditionExpression": "amount >= :a",
        "ExpressionAttributeValues": {":a": amount},
    }}


def _put(item: dict, condition: str | None = None) -> dict:
    op = {"TableName": TABLE_NAME, "Item": item}
    if condition:
        op["ConditionExpression"] = condition
    return {"Put": op}


def _transact(items: list, on_condition_fail):
    try:
        table().meta.client.transact_write_items(TransactItems=items)
    except ClientError as error:
        if error.response["Error"]["Code"] == "TransactionCanceledException":
            raise on_condition_fail
        raise


def ensure_profile(user: User) -> dict:
    """The person's profile, created on first visit, with their verified email and number registered for payments."""
    pk = f"USER#{user.sub}"
    profile = table().get_item(Key={"pk": pk, "sk": "PROFILE"}).get("Item")
    changed = not profile
    if not profile:
        profile = {"pk": pk, "sk": "PROFILE", "name": user.name, "currency": "USD", "country": "", "created": _now()}
    for field in ("name", "email", "phone"):
        value = getattr(user, field)
        # A field the admin set by hand stays as they set it
        if value and profile.get(field) != value and field not in (profile.get("adminSet") or []):
            profile[field] = value
            changed = True
    if changed:
        table().put_item(Item=profile)
        for handle in (user.email, user.phone):
            if handle:
                table().put_item(Item={"pk": f"HANDLE#{handle}", "sk": "HANDLE", "sub": user.sub})
    return profile


def update_profile(sub: str, **fields) -> dict:
    fields = {k: v for k, v in fields.items() if v is not None}
    if fields:
        table().update_item(
            Key={"pk": f"USER#{sub}", "sk": "PROFILE"},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
            ExpressionAttributeNames={f"#{k}": k for k in fields},
            ExpressionAttributeValues={f":{k}": v for k, v in fields.items()},
        )
    return table().get_item(Key={"pk": f"USER#{sub}", "sk": "PROFILE"})["Item"]


def balances(sub: str) -> dict[str, Decimal]:
    items = table().query(KeyConditionExpression=Key("pk").eq(f"USER#{sub}") & Key("sk").begins_with("BAL#"))["Items"]
    return {item["currency"]: item["amount"] for item in items if item["amount"] != 0}


# Bookkeeping fields on a statement line that the person never sees
INTERNAL = ("pk", "sk", "queue", "checking")


def transactions(sub: str, limit: int = 50) -> list[dict]:
    items = table().query(
        KeyConditionExpression=Key("pk").eq(f"USER#{sub}") & Key("sk").begins_with("TX#"),
        ScanIndexForward=False, Limit=limit,
    )["Items"]
    return [{k: v for k, v in item.items() if k not in INTERNAL} for item in items]


TRACKING = re.compile(r"^(?:LP)?([0-9A-F]{16})$")


def tracking_number(tx_id: str) -> str:
    """The number people track a payment by: LP-6A58-8644-EBF8-4D63 for line 6a588644ebf84d63."""
    raw = tx_id.upper()
    return "LP-" + "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def tx_id_from_tracking(number: str) -> str | None:
    """The line id in a tracking number, however it was typed (dashes, spaces, case, with or without LP)."""
    found = TRACKING.match(re.sub(r"[\s-]", "", str(number or "")).upper())
    return found.group(1).lower() if found else None


def find_tx(sub: str, tx_id: str) -> dict | None:
    """One of the person's statement lines by id (newest first, so a recent payment is found fast)."""
    start: dict = {}
    while True:
        page = table().query(KeyConditionExpression=Key("pk").eq(f"USER#{sub}") & Key("sk").begins_with("TX#"),
                             FilterExpression=Attr("id").eq(tx_id), ScanIndexForward=False, **start)
        for item in page["Items"]:
            return item
        if "LastEvaluatedKey" not in page:
            return None
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def _cutoff(older_than_seconds: int) -> str:
    return "TX#" + (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)).isoformat(timespec="milliseconds")


def pending(sub: str, kind: str, older_than_seconds: int = 60) -> list[dict]:
    """The person's pending withdrawals or bank top-ups, old enough that no request is still working on them."""
    return table().query(
        KeyConditionExpression=Key("pk").eq(f"USER#{sub}") & Key("sk").between("TX#", _cutoff(older_than_seconds)),
        FilterExpression=Attr("kind").eq(kind) & Attr("status").eq("pending"),
    )["Items"]


def all_pending(queue: str, older_than_seconds: int = 60) -> list[dict]:
    """Everyone's pending withdrawals or bank top-ups, from the sparse index; the sweep re-reads each before acting."""
    items, start = [], {}
    while True:
        page = table().query(
            IndexName="pending",
            KeyConditionExpression=Key("queue").eq(queue) & Key("sk").lte(_cutoff(older_than_seconds)),
            **start,
        )
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return items
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def get_item(pk: str, sk: str) -> dict | None:
    return table().get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")


def find_recipient(handle: str) -> dict | None:
    item = table().get_item(Key={"pk": f"HANDLE#{handle}", "sk": "HANDLE"}).get("Item")
    if not item:
        return None
    profile = table().get_item(Key={"pk": f"USER#{item['sub']}", "sk": "PROFILE"}).get("Item") or {}
    return {"sub": item["sub"], "name": profile.get("name", "")}


def credit_topup(sub: str, session_id: str, currency: str, amount: Decimal,
                 bonus: Decimal = Decimal(0), extras: list | None = None, counterparty: str = "Stripe") -> bool:
    """Credit a paid Stripe Checkout session or PayPal order, at most once. A promo code's bonus is added to the same balance update,
    with extras (spending the code) in the same transaction; if they can't go in (the code ran out meanwhile), the
    top-up is credited without the bonus. A bank payment shown as pending has its line marked paid instead of a new
    one. True when the bonus went in."""
    waiting = get_item(f"TOPUP#{session_id}", "PENDING")
    line = _settle(f"USER#{sub}", waiting["tx"], "paid") if waiting else _put(
        _tx_item(sub, "topup", currency, amount, reference=session_id, counterparty=counterparty))

    def writes(credit: Decimal) -> list:
        return [
            _put({"pk": f"TOPUP#{session_id}", "sk": "TOPUP", "sub": sub, "at": _now()}, "attribute_not_exists(pk)"),
            _credit(sub, currency, credit),
            line,
        ]

    base = writes(amount)
    if extras:
        try:
            table().meta.client.transact_write_items(TransactItems=writes(amount + bonus) + extras)
            return True
        except ClientError as error:
            if error.response["Error"]["Code"] != "TransactionCanceledException":
                raise
    _transact(base, AlreadyApplied())
    return False


def start_topup(sub: str, session_id: str, currency: str, amount: Decimal, counterparty: str = "Bank account"):
    """A bank payment Stripe hasn't received yet: a pending line on the statement, nothing on the balance until
    credit_topup. Once per payment."""
    tx = _tx_item(sub, "topup", currency, amount, reference=session_id, counterparty=counterparty,
                  status="pending", queue="topup")
    try:
        _transact([
            _put({"pk": f"TOPUP#{session_id}", "sk": "PENDING", "sub": sub, "tx": tx["sk"]}, "attribute_not_exists(pk)"),
            _put(tx),
        ], AlreadyApplied())
    except AlreadyApplied:
        pass


# One-tap payments being made: CHARGE#<payment intent>, on the pending index (queue "charge") until Lyrpay knows how
# they ended. Its sort key isn't TX#, so it never shows on a statement or sends a receipt

def open_charge(intent_id: str, sub: str):
    """Written before the card or bank is charged; once per payment."""
    try:
        _transact([_put({"pk": f"CHARGE#{intent_id}", "sk": "CHARGE", "sub": sub, "at": _now(), "status": "pending",
                         "queue": "charge"}, "attribute_not_exists(pk)")], AlreadyApplied())
    except AlreadyApplied:
        pass  # the same tap sent twice


def close_charge(intent_id: str, status: str):
    table().update_item(
        Key={"pk": f"CHARGE#{intent_id}", "sk": "CHARGE"}, UpdateExpression="SET #s = :s REMOVE queue",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": status},
    )


def reserve_one_tap(sub: str, usd: Decimal, most: Decimal) -> bool:
    """Count an amount toward the person's one-tap limit for today (UTC), in one step so taps at the same moment can't
    pass it together. False, counting nothing, when it would go over. Declined cards count too, against card testing."""
    try:
        table().update_item(
            Key={"pk": f"ONETAP#{sub}", "sk": _now()[:10]}, UpdateExpression="ADD usd :usd",
            ConditionExpression="attribute_not_exists(usd) OR usd <= :room",
            ExpressionAttributeValues={":usd": usd, ":room": most - usd},
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def save_paypal_order(order_id: str, **fields):
    """What a PayPal order was opened for (whose, what it credits, what it charges), read back when it's paid."""
    _transact([_put({"pk": f"PAYPAL#{order_id}", "sk": "ORDER", "at": _now(), **fields}, "attribute_not_exists(pk)")],
              AlreadyApplied())


def save_dlocal_payment(ref: str, payment_id: str, **fields):
    """What a dLocal payment was opened for, by Lyrpay's reference, and the reference by dLocal's payment id (its
    notifications carry only that id)."""
    _transact([
        _put({"pk": f"DLOCAL#{ref}", "sk": "ORDER", "at": _now(), "payment": payment_id, **fields}, "attribute_not_exists(pk)"),
        _put({"pk": f"DLOCALPAY#{payment_id}", "sk": "REF", "ref": ref}, "attribute_not_exists(pk)"),
    ], AlreadyApplied())


def note_paypal_capture(order_id: str, capture_id: str):
    table().update_item(Key={"pk": f"PAYPAL#{order_id}", "sk": "ORDER"}, UpdateExpression="SET capture = :c",
                        ExpressionAttributeValues={":c": capture_id})


def fail_topup(tx: dict):
    """The bank didn't pay: the pending line is marked failed. Nothing was on the balance."""
    try:
        _transact([_settle(tx["pk"], tx["sk"], "failed")], AlreadyApplied())
    except AlreadyApplied:
        pass  # already settled by the sweep or another request


def convert(sub: str, source: str, amount: Decimal, target: str, received: Decimal, rate: Decimal, extra: list | None = None):
    """extra: writes that happen with the conversion or not at all (the points it earns)."""
    _transact([
        _debit(sub, source, amount),
        _credit(sub, target, received),
        _put(_tx_item(sub, "convert", source, -amount, toCurrency=target, toAmount=received, rate=rate)),
        *(extra or []),
    ], InsufficientFunds())


def transfer(sender: User, sender_name: str, recipient: dict, currency: str, amount: Decimal, note: str):
    _transact([
        _debit(sender.sub, currency, amount),
        _credit(recipient["sub"], currency, amount),
        _put(_tx_item(sender.sub, "send", currency, -amount, counterparty=recipient["name"], note=note)),
        _put(_tx_item(recipient["sub"], "receive", currency, amount, counterparty=sender_name, note=note)),
    ], InsufficientFunds())


def bulk_transfer(sender_sub: str, sender_name: str, currency: str, payments: list[tuple[dict, Decimal, str]]):
    """Pay several people at once, all or nothing: one debit, then a credit per recipient and a line on each statement."""
    total = sum((amount for _, amount, _ in payments), Decimal(0))
    credits: dict[str, Decimal] = {}
    items = [_debit(sender_sub, currency, total)]
    for recipient, amount, note in payments:
        # One update per balance, since a transaction can't touch the same item twice
        credits[recipient["sub"]] = credits.get(recipient["sub"], Decimal(0)) + amount
        items.append(_put(_tx_item(sender_sub, "send", currency, -amount, counterparty=recipient["name"], note=note, batch=True)))
        items.append(_put(_tx_item(recipient["sub"], "receive", currency, amount, counterparty=sender_name, note=note)))
    items += [_credit(sub, currency, amount) for sub, amount in credits.items()]
    _transact(items, InsufficientFunds())


def start_withdrawal(sub: str, currency: str, amount: Decimal, rail: str = "", counterparty: str = "Bank account", **extra) -> dict:
    """Take the amount off the balance before Stripe, Plaid (rail="plaid") or Wise (rail="wise") moves it, so it can't be
    spent twice meanwhile. extra: what the rail needs to send it (Wise: recipient and source amount)."""
    tx = _tx_item(sub, "withdraw", currency, -amount, counterparty=counterparty, status="pending", queue="withdraw", rail=rail,
                  **extra)
    _transact([_debit(sub, currency, amount), _put(tx)], InsufficientFunds())
    return tx


def finish_withdrawal(tx: dict, transfer_id: str):
    try:
        table().update_item(
            Key={"pk": tx["pk"], "sk": tx["sk"]},
            UpdateExpression="SET #s = :s, #r = :r REMOVE queue, waiting",
            ConditionExpression="#s = :pending",
            ExpressionAttributeNames={"#s": "status", "#r": "reference"},
            ExpressionAttributeValues={":s": "paid", ":r": transfer_id, ":pending": "pending"},
        )
    except ClientError as error:
        # Already settled by the sweep or another request
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def note_transfer(tx: dict, transfer_id: str):
    """Record the bank transfer made for a withdrawal that is still on its way."""
    table().update_item(
        Key={"pk": tx["pk"], "sk": tx["sk"]}, UpdateExpression="SET #r = :r REMOVE waiting",
        ExpressionAttributeNames={"#r": "reference"}, ExpressionAttributeValues={":r": transfer_id},
    )
    tx["reference"] = transfer_id
    tx.pop("waiting", None)


# One provider check per withdrawal at a time: the tracking page, the wallet and the sweep can all ask at once
CHECK_LOCK_SECONDS = int(os.getenv("CHECK_LOCK_SECONDS", "20"))


def claim_check(tx: dict, seconds: int | None = None) -> bool:
    """Take the right to ask the provider about this pending line now; False if another check began moments ago
    (seconds, CHECK_LOCK_SECONDS unless given)."""
    seconds = CHECK_LOCK_SECONDS if seconds is None else seconds
    now = datetime.now(timezone.utc)
    try:
        table().update_item(
            Key={"pk": tx["pk"], "sk": tx["sk"]}, UpdateExpression="SET checking = :now",
            ConditionExpression="attribute_not_exists(checking) OR checking <= :cutoff",
            ExpressionAttributeValues={":now": now.isoformat(timespec="milliseconds"),
                                       ":cutoff": (now - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")},
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def note_attempt(tx: dict):
    """Count a withdrawal try Stripe couldn't fund, so the next try uses a fresh idempotency key, and note that it is
    waiting for Lyrpay's payout funds to clear (the tracker shows it)."""
    tx["attempt"] = int(tx.get("attempt", 0)) + 1
    tx["waiting"] = "funds"
    table().update_item(
        Key={"pk": tx["pk"], "sk": tx["sk"]}, UpdateExpression="SET attempt = :a, waiting = :w",
        ExpressionAttributeValues={":a": tx["attempt"], ":w": "funds"},
    )


def note_bank_refused(tx: dict):
    """The bank refused the payout and the money isn't back with Lyrpay yet (the tracker shows it)."""
    if tx.get("waiting") == "bank":
        return
    tx["waiting"] = "bank"
    table().update_item(
        Key={"pk": tx["pk"], "sk": tx["sk"]}, UpdateExpression="SET waiting = :w", ConditionExpression="#s = :pending",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":w": "bank", ":pending": "pending"},
    )


def _settle(pk: str, sk: str, status: str) -> dict:
    """Take a pending line off the queue with its outcome, only if it is still pending."""
    return {"Update": {
        "TableName": TABLE_NAME, "Key": {"pk": pk, "sk": sk},
        "UpdateExpression": "SET #s = :s REMOVE queue, waiting",
        "ConditionExpression": "#s = :pending",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": {":s": status, ":pending": "pending"},
    }}


def note_instant(tx: dict, outcome: str, payout_id: str = ""):
    """How an instant withdrawal went: 'sent' (paid out in minutes, the fee kept) or 'standard' (Stripe couldn't pay it
    instantly, so it goes on the usual schedule and no fee is taken)."""
    table().update_item(
        Key={"pk": tx["pk"], "sk": tx["sk"]}, UpdateExpression="SET instant = :o, payout = :p",
        ExpressionAttributeValues={":o": outcome, ":p": payout_id},
    )
    tx["instant"], tx["payout"] = outcome, payout_id


def fail_withdrawal(tx: dict):
    """The transfer was refused or returned: put the money back on the balance."""
    sub = tx["pk"].removeprefix("USER#")
    _transact([_credit(sub, tx["currency"], -tx["amount"]), _settle(tx["pk"], tx["sk"], "failed")], AlreadyApplied())


def mark_welcomed(sub: str) -> bool:
    """Record that the welcome email is going out; False if it already went."""
    try:
        table().update_item(
            Key={"pk": f"USER#{sub}", "sk": "PROFILE"},
            UpdateExpression="SET welcomed = :at",
            ConditionExpression="attribute_exists(pk) AND attribute_not_exists(welcomed)",
            ExpressionAttributeValues={":at": _now()},
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _scan(**kwargs) -> list[dict]:
    items, start = [], {}
    while True:
        page = table().scan(**kwargs, **start)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return items
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def profiles() -> list[dict]:
    return _scan(FilterExpression=Attr("sk").eq("PROFILE"))


def opt_out(email: str):
    table().put_item(Item={"pk": f"OPTOUT#{email}", "sk": "OPTOUT", "at": _now()})


def opted_out(email: str) -> bool:
    return bool(table().get_item(Key={"pk": f"OPTOUT#{email}", "sk": "OPTOUT"}).get("Item"))


def opted_out_emails() -> set[str]:
    return {item["pk"].removeprefix("OPTOUT#") for item in _scan(FilterExpression=Attr("sk").eq("OPTOUT"))}


def claim_update(campaign: str, email: str) -> bool:
    """Reserve one send of a campaign to an address; False if it was already sent."""
    try:
        table().put_item(
            Item={"pk": f"UPDATE#{campaign}", "sk": email, "at": _now()}, ConditionExpression="attribute_not_exists(pk)",
        )
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def release_update(campaign: str, email: str):
    table().delete_item(Key={"pk": f"UPDATE#{campaign}", "sk": email})


def everything() -> dict[str, list[dict]]:
    """The whole ledger in one scan, grouped for the admin overview: profiles, balances, transactions, opt-outs."""
    groups: dict[str, list[dict]] = {
        "profiles": [], "balances": [], "transactions": [], "optouts": [], "gifts": [], "coupons": [], "cards": [],
    }
    for item in _scan():
        sk = item["sk"]
        if sk == "PROFILE":
            groups["profiles"].append(item)
        elif sk.startswith("BAL#"):
            groups["balances"].append(item)
        elif sk.startswith("CARD#"):
            groups["cards"].append(item)
        elif sk.startswith("TX#"):
            groups["transactions"].append(item)
        elif sk == "OPTOUT":
            groups["optouts"].append(item)
        elif sk == "GIFT":
            groups["gifts"].append(item)
        elif sk == "COUPON":
            groups["coupons"].append(item)
    return groups


# Bank transfers to Lyrpay's Wise account details carry a personal reference, LP + 8 letters/digits (no 0/O/1/I/L,
# which people misread), so a deposit is credited to whoever it names.
DEPOSIT_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
DEPOSIT_REFERENCE = re.compile(r"(?<![A-Z0-9])LP ?([2-9A-HJKMNP-Z]{8})(?![A-Z0-9])")


def deposit_reference(sub: str) -> str:
    """The person's bank transfer reference, made once and kept: the same every time they add money."""
    profile = get_item(f"USER#{sub}", "PROFILE") or {}
    if profile.get("depositRef"):
        return profile["depositRef"]
    import secrets
    for _ in range(8):
        code = "LP" + "".join(secrets.choice(DEPOSIT_ALPHABET) for _ in range(8))
        try:
            _transact([
                _put({"pk": f"DEPREF#{code}", "sk": "DEPREF", "sub": sub, "at": _now()}, "attribute_not_exists(pk)"),
                {"Update": {"TableName": TABLE_NAME, "Key": {"pk": f"USER#{sub}", "sk": "PROFILE"},
                            "UpdateExpression": "SET depositRef = :c", "ConditionExpression": "attribute_not_exists(depositRef)",
                            "ExpressionAttributeValues": {":c": code}}},
            ], AlreadyApplied())
            return code
        except AlreadyApplied:
            # The code was taken, or another request gave the person one first
            profile = get_item(f"USER#{sub}", "PROFILE") or {}
            if profile.get("depositRef"):
                return profile["depositRef"]
    raise RuntimeError("Couldn't make a deposit reference")


def deposit_owner(text: str) -> tuple[str, str] | None:
    """(sub, reference) for the first Lyrpay reference found in a bank transfer's reference text."""
    for match in DEPOSIT_REFERENCE.finditer((text or "").upper()):
        code = "LP" + match.group(1)
        found = get_item(f"DEPREF#{code}", "DEPREF")
        if found:
            return found["sub"], code
    return None


def note_unmatched_deposit(deposit_id: str, **fields) -> bool:
    """A bank transfer with no Lyrpay reference that matches anyone, kept once for support. True the first time."""
    try:
        _transact([_put({"pk": f"WISEIN#{deposit_id}", "sk": "UNMATCHED", "at": _now(), **fields}, "attribute_not_exists(pk)")],
                  AlreadyApplied())
        return True
    except AlreadyApplied:
        return False
