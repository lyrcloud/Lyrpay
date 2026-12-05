"""Money requests and personal pay codes.

  REQ#<id>       REQ       a request: from (sub), fromName, to (payer sub, or "" for anyone with the link), toName,
                           currency, amount, note, status (open, paid, declined, cancelled), created, paidBy, paidAt
  USER#<sub>     REQOUT#<created>#<id>  points the requester at it
  USER#<sub>     REQIN#<created>#<id>   points the person asked to pay at it (only when someone was named)
  PAYCODE#<code> PAYCODE   sub: the code in a person's "pay me" QR (lyrpay.com/to/<code>), kept on their profile as payCode

Paying a request is one DynamoDB transaction: the payer's debit, the requester's credit, both statement lines and
the request turning from open to paid. Two people paying the same link, or paying a cancelled one, can't both succeed.
"""
import re
import secrets
import uuid
from decimal import Decimal

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from app import ledger

OPEN_LIMIT = 50  # open requests one person can have at once, so no one is flooded
CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"  # no 0/o, 1/l/i: easy to read out
REQUEST_ID = re.compile(r"^req_[0-9a-f]{20}$")
PAY_CODE = re.compile(r"^[2-9a-hjkmnp-z]{8}$")
# What a scanned QR or a pasted link holds: lyrpay.com/r/<id> (a request) or lyrpay.com/to/<code> (someone's code)
REQUEST_LINK = re.compile(r"(?:^|/)r/(req_[0-9a-f]{20})(?:[/?#]|$)")
CODE_LINK = re.compile(r"(?:^|/)to/([2-9a-hjkmnp-z]{8})(?:[/?#]|$)")


class NotOpen(Exception):
    pass


def new_request_id() -> str:
    return "req_" + uuid.uuid4().hex[:20]


def get(request_id: str) -> dict | None:
    if not REQUEST_ID.match(request_id or ""):
        return None
    return ledger.get_item(f"REQ#{request_id}", "REQ")


def open_count(sub: str) -> int:
    return sum(1 for r in outgoing(sub, 200) if r.get("status") == "open")


def create(requester_sub: str, requester_name: str, currency: str, amount: Decimal, note: str,
           payer: dict | None = None) -> dict:
    if open_count(requester_sub) >= OPEN_LIMIT:
        raise ValueError(f"You have {OPEN_LIMIT} open requests. Cancel some before asking for more.")
    at = ledger._now()
    request_id = new_request_id()
    item = {
        "pk": f"REQ#{request_id}", "sk": "REQ", "id": request_id, "from": requester_sub, "fromName": requester_name,
        "to": payer["sub"] if payer else "", "toName": payer["name"] if payer else "",
        "currency": currency, "amount": amount, "note": note, "status": "open", "created": at,
    }
    writes = [
        ledger._put(item, "attribute_not_exists(pk)"),
        ledger._put({"pk": f"USER#{requester_sub}", "sk": f"REQOUT#{at}#{request_id}", "id": request_id}),
    ]
    if payer:
        writes.append(ledger._put({"pk": f"USER#{payer['sub']}", "sk": f"REQIN#{at}#{request_id}", "id": request_id}))
    ledger._transact(writes, ledger.AlreadyApplied())
    return item


def _listed(sub: str, prefix: str, limit: int) -> list[dict]:
    pointers = ledger.table().query(
        KeyConditionExpression=Key("pk").eq(f"USER#{sub}") & Key("sk").begins_with(prefix),
        ScanIndexForward=False, Limit=limit,
    )["Items"]
    ids = [p["id"] for p in pointers]
    if not ids:
        return []
    found: dict[str, dict] = {}
    keys = [{"pk": f"REQ#{i}", "sk": "REQ"} for i in ids]
    for start in range(0, len(keys), 100):
        batch = {ledger.TABLE_NAME: {"Keys": keys[start:start + 100]}}
        while batch:
            # The resource's client takes and returns plain Python values, as the ledger's transactions do
            page = ledger.table().meta.client.batch_get_item(RequestItems=batch)
            for item in page["Responses"].get(ledger.TABLE_NAME, []):
                found[item["id"]] = item
            batch = page.get("UnprocessedKeys") or {}
    return [found[i] for i in ids if i in found]


def outgoing(sub: str, limit: int = 30) -> list[dict]:
    return _listed(sub, "REQOUT#", limit)


def incoming(sub: str, limit: int = 30) -> list[dict]:
    return _listed(sub, "REQIN#", limit)


def _close(request_id: str, status: str, condition_extra: str = "", values: dict | None = None,
           sets: dict | None = None) -> dict:
    sets = {"status": status, **(sets or {})}
    return {"Update": {
        "TableName": ledger.TABLE_NAME, "Key": {"pk": f"REQ#{request_id}", "sk": "REQ"},
        "UpdateExpression": "SET " + ", ".join(f"#{k} = :{k}" for k in sets),
        "ConditionExpression": "#status = :open" + condition_extra,
        "ExpressionAttributeNames": {f"#{k}": k for k in sets},
        "ExpressionAttributeValues": {":open": "open", **{f":{k}": v for k, v in sets.items()}, **(values or {})},
    }}


def pay(request: dict, payer_sub: str, payer_name: str):
    """Pay an open request from the payer's balance in its currency. NotOpen if it was paid, declined or cancelled
    meanwhile; ledger.InsufficientFunds if the balance doesn't cover it."""
    request_id, currency, amount = request["id"], request["currency"], Decimal(request["amount"])
    note = request.get("note") or ""
    items = [
        ledger._debit(payer_sub, currency, amount),
        ledger._credit(request["from"], currency, amount),
        ledger._put(ledger._tx_item(payer_sub, "send", currency, -amount, counterparty=request.get("fromName", ""),
                                    note=note, request=request_id)),
        ledger._put(ledger._tx_item(request["from"], "receive", currency, amount, counterparty=payer_name,
                                    note=note, request=request_id)),
        _close(request_id, "paid", sets={"paidBy": payer_sub, "payerName": payer_name, "paidAt": ledger._now()}),
    ]
    try:
        ledger.table().meta.client.transact_write_items(TransactItems=items)
    except ClientError as error:
        if error.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        reasons = error.response.get("CancellationReasons") or []
        if len(reasons) > 4 and reasons[4].get("Code") == "ConditionalCheckFailed":
            raise NotOpen()
        if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
            raise ledger.InsufficientFunds()
        # No reasons given: re-read to tell which it was
        current = get(request_id) or {}
        if current.get("status") != "open":
            raise NotOpen()
        raise ledger.InsufficientFunds()


def close(request_id: str, status: str):
    """Decline (by the payer) or cancel (by the requester) an open request."""
    ledger._transact([_close(request_id, status, sets={"closedAt": ledger._now()})], NotOpen())


def pay_code(sub: str, profile: dict) -> str:
    """The person's own pay code, made the first time it's asked for."""
    if profile.get("payCode"):
        return profile["payCode"]
    for _ in range(5):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        try:
            ledger._transact([ledger._put({"pk": f"PAYCODE#{code}", "sk": "PAYCODE", "sub": sub}, "attribute_not_exists(pk)")],
                             ledger.AlreadyApplied())
        except ledger.AlreadyApplied:
            continue
        ledger.update_profile(sub, payCode=code)
        return code
    raise RuntimeError("Couldn't make a pay code")


def code_owner(code: str) -> str | None:
    if not PAY_CODE.match(code or ""):
        return None
    item = ledger.get_item(f"PAYCODE#{code}", "PAYCODE")
    return item["sub"] if item else None


def code_in(text: str) -> str | None:
    """A pay code in what was scanned or typed: the bare code or a lyrpay.com/to/<code> link."""
    raw = (text or "").strip()
    if PAY_CODE.match(raw.lower()):
        return raw.lower()
    found = CODE_LINK.search(raw)
    return found.group(1) if found else None
