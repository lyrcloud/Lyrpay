import os

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_dummy")
os.environ.setdefault("MAIL_SIGNING_KEY", "test-signing-key")

from app import limits, main  # noqa: E402
from app.auth import User, current_user  # noqa: E402

ALICE = User(sub="alice", email="alice@example.com", phone="", name="Alice")


@pytest.fixture
def counted(monkeypatch):
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName="lyrpay-rate-limits",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(limits, "TABLE", "lyrpay-rate-limits")
        monkeypatch.setattr(limits, "_table", None)
        yield
    main.app.dependency_overrides.clear()


def test_signup_texts_are_capped_per_visitor_before_any_is_relayed(counted, monkeypatch):
    relayed = []

    class Relay:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, **_):
            relayed.append(url)
            return type("R", (), {"status_code": 200, "json": lambda self: {}})()

    monkeypatch.setattr(main.httpx, "AsyncClient", Relay)
    client = TestClient(main.app)
    statuses = [client.post("/api/auth/phone/send", json={"phone": "+15550000000"}).status_code for _ in range(7)]
    assert statuses == [200] * limits.SIGNUP_TEXTS_PER_VISITOR_HOUR + [429, 429]
    assert len(relayed) == limits.SIGNUP_TEXTS_PER_VISITOR_HOUR
    # Checking codes has its own, larger allowance
    assert client.post("/api/auth/phone/register", json={}).status_code == 200


def test_changes_are_capped_per_person_but_reading_is_not(counted, monkeypatch):
    monkeypatch.setattr(limits, "CHANGES_PER_PERSON_HOUR", 2)
    main.app.dependency_overrides[current_user] = lambda: ALICE
    client = TestClient(main.app, raise_server_exceptions=False)  # no ledger here: only the limit matters
    body = {"currency": "EUR"}
    assert client.post("/api/requests/nope/decline", json=body).status_code != 429
    assert client.post("/api/requests/nope/decline", json=body).status_code != 429
    refused = client.post("/api/requests/nope/decline", json=body)
    assert refused.status_code == 429 and "a while" in refused.json()["detail"]
    assert client.get("/api/kyc").status_code != 429


def test_a_broken_counter_lets_requests_through(monkeypatch):
    monkeypatch.setattr(limits, "TABLE", "lyrpay-rate-limits")
    monkeypatch.setattr(limits, "_table", type("T", (), {"update_item": lambda self, **_: 1 / 0})())
    assert limits.count("change#alice") == 0
    limits.change("alice")


def test_only_requests_through_cloudfront_reach_the_api(monkeypatch):
    monkeypatch.setattr(main, "ORIGIN_VERIFY", "s3cret-from-cloudfront")
    monkeypatch.setattr(main.rates, "usd_rates", lambda: {"updated": "today", "rates": {"USD": 1}})
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/api/rates").status_code == 403
    assert client.get("/api/rates", headers={"X-Lyrpay-Origin": "wrong"}).status_code == 403
    assert client.post("/api/stripe/issuing", content=b"{}").status_code == 403
    assert client.get("/api/rates", headers={"X-Lyrpay-Origin": "s3cret-from-cloudfront"}).status_code != 403
