from decimal import Decimal

from app import ledger, mail
from tests.test_api import ALICE, BOB, as_user, aws  # noqa: F401  (fixtures)
from app.auth import User

CAROL = User(sub="carol", email="carol@example.com", phone="", name="Carol")


def fund(sub, amount, currency="USD"):
    ledger.table().put_item(Item={"pk": f"USER#{sub}", "sk": f"BAL#{currency}", "amount": Decimal(amount), "currency": currency})


def test_request_from_someone_is_paid_once(as_user, monkeypatch):
    sent = []
    monkeypatch.setattr(mail, "payment_request", lambda profile, request, text: sent.append((profile.get("name"), text)) or True)
    as_user(BOB).get("/api/me")
    alice, bob = as_user(ALICE), None
    made = alice.post("/api/requests", json={"amount": "12.50", "currency": "USD", "note": "Dinner", "payer": "+14155552671"})
    assert made.status_code == 200, made.text
    request = made.json()["request"]
    assert request["status"] == "open" and request["toName"] == "Bob" and request["link"].endswith(f"/r/{request['id']}")
    assert made.json()["notified"] and sent == [("Bob", "12.50 USD")]

    bob = as_user(BOB)
    incoming = bob.get("/api/requests").json()["incoming"]
    assert [r["id"] for r in incoming] == [request["id"]]

    # Not enough money: nothing moves and the request stays open
    assert bob.post(f"/api/requests/{request['id']}/pay").status_code == 409
    assert bob.get(f"/api/requests/{request['id']}").json()["request"]["status"] == "open"

    fund("bob", "20")
    paid = bob.post(f"/api/requests/{request['id']}/pay")
    assert paid.status_code == 200, paid.text
    assert paid.json()["balances"] == {"USD": "7.50"}
    assert paid.json()["request"]["status"] == "paid"
    assert bob.post(f"/api/requests/{request['id']}/pay").status_code == 409
    assert as_user(BOB).get("/api/me").json()["balances"] == {"USD": "7.50"}

    alice_view = as_user(ALICE).get("/api/me").json()
    assert alice_view["balances"] == {"USD": "12.50"}
    assert alice_view["transactions"][0]["kind"] == "receive" and alice_view["transactions"][0]["note"] == "Dinner"
    outgoing = as_user(ALICE).get("/api/requests").json()["outgoing"][0]
    assert outgoing["status"] == "paid" and outgoing["payerName"] == "Bob"


def test_link_request_can_be_paid_by_anyone_but_only_once(as_user):
    request = as_user(ALICE).post("/api/requests", json={"amount": "5", "currency": "USD"}).json()["request"]
    assert request["forAnyone"]
    as_user(ALICE).get("/api/me")
    fund("bob", "10")
    fund("carol", "10")
    assert as_user(BOB).post(f"/api/requests/{request['id']}/pay").status_code == 200
    # Once paid, a stranger can't see it any more, let alone pay it twice
    assert as_user(CAROL).post(f"/api/requests/{request['id']}/pay").status_code == 404
    assert as_user(CAROL).get("/api/me").json()["balances"] == {"USD": "10.00"}


def test_named_request_is_private_and_cannot_be_self_paid(as_user):
    as_user(BOB).get("/api/me")
    request = as_user(ALICE).post("/api/requests", json={"amount": "5", "currency": "USD", "payer": "+14155552671"}).json()["request"]
    assert as_user(CAROL).get(f"/api/requests/{request['id']}").status_code == 404
    fund("alice", "10")
    assert as_user(ALICE).post(f"/api/requests/{request['id']}/pay").status_code == 400


def test_decline_and_cancel(as_user):
    as_user(BOB).get("/api/me")
    alice = as_user(ALICE)
    first = alice.post("/api/requests", json={"amount": "5", "currency": "USD", "payer": "+14155552671"}).json()["request"]
    second = alice.post("/api/requests", json={"amount": "6", "currency": "USD", "payer": "+14155552671"}).json()["request"]

    assert as_user(ALICE).post(f"/api/requests/{first['id']}/decline").status_code == 400
    assert as_user(BOB).post(f"/api/requests/{first['id']}/decline").json()["request"]["status"] == "declined"
    assert as_user(BOB).post(f"/api/requests/{second['id']}/cancel").status_code == 400
    assert as_user(ALICE).post(f"/api/requests/{second['id']}/cancel").json()["request"]["status"] == "cancelled"

    fund("bob", "20")
    for request in (first, second):
        assert as_user(BOB).post(f"/api/requests/{request['id']}/pay").status_code == 409
    assert as_user(BOB).get("/api/me").json()["balances"] == {"USD": "20.00"}


def test_pay_code_from_a_qr_pays_its_owner(as_user):
    code = as_user(ALICE).get("/api/paycode").json()
    assert as_user(ALICE).get("/api/paycode").json()["code"] == code["code"]  # stable
    assert code["link"].endswith(f"/to/{code['code']}")

    fund("bob", "10")
    bob = as_user(BOB)
    assert bob.get("/api/recipient", params={"q": code["link"]}).json()["name"] == "Alice"
    sent = bob.post("/api/transfer", json={"to": code["link"], "amount": "4", "currency": "USD"})
    assert sent.status_code == 200 and sent.json()["sentTo"] == "Alice"
    assert as_user(ALICE).get("/api/me").json()["balances"] == {"USD": "4.00"}

    assert as_user(ALICE).get("/api/recipient", params={"q": code["code"]}).status_code == 400  # that's you
    assert bob.get("/api/recipient", params={"q": "zzzzzzzz"}).status_code == 409


def test_bad_amounts_are_refused(as_user):
    assert as_user(ALICE).post("/api/requests", json={"amount": "0", "currency": "USD"}).status_code == 400
    assert as_user(ALICE).post("/api/requests", json={"amount": "abc", "currency": "USD"}).status_code == 400
