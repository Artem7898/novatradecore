"""A no-network sandbox and cross-version contract for scoped history."""

import json
import os
from pathlib import Path

import pytest
from django.core import signing
from django.db import OperationalError
from django.db.models import QuerySet
from django.test import Client
from django.urls import resolve
from django.utils import timezone

from trades.models import Trade
from trades.schemas.requests import TradeSchemaIn
from trades.services.ingest_trade import IngestTradeService

READ = "/api/v2/trades/"
WRITE = "/api/v1/trades/ingest/"
SPEC = json.loads((Path(__file__).resolve().parents[1] / "docs/openapi.json").read_text())
pytestmark = pytest.mark.django_db


def policy(monkeypatch, scopes=("trades:read", "trades:write"), limit=100):
    monkeypatch.setenv(
        "NOVA_ACCESS_POLICY",
        json.dumps(
            {
                "tenants": {
                    "alpha": {"exchanges": ["binance", "kraken"], "limit": limit},
                    "beta": {"exchanges": ["other"], "limit": 100},
                },
                "clients": {
                    "test-client": {"tenant": "alpha", "scopes": scopes},
                    "beta-client": {"tenant": "beta", "scopes": ["trades:read"]},
                },
            }
        ),
    )


@pytest.fixture
def reader(monkeypatch, settings, auth_headers):
    settings.INGEST_API_TOKENS = {**settings.INGEST_API_TOKENS, "beta-client": "beta-sandbox-token"}
    policy(monkeypatch)
    return Client(headers=auth_headers)


@pytest.fixture
def records(trade_payload):
    for n, exchange in enumerate(("binance", "other", "binance", "kraken", "binance")):
        fields = {**trade_payload, "trade_id": str(n), "exchange_id": exchange, "side": "SELL" if n == 3 else "BUY"}
        IngestTradeService().persist(TradeSchemaIn.model_validate(fields))
    Trade.objects.update(created_at=timezone.now())


@pytest.mark.django_db(transaction=True)
def test_sandbox_contract(reader, trade_payload):
    assert SPEC["openapi"] == "3.1.0"
    assert resolve(READ).url_name == "list_trades"
    schemas = SPEC["components"]["schemas"]
    assert set(trade_payload) == set(schemas["TradeInput"]["required"])
    for status in (201, 200):
        response = reader.post(WRITE, trade_payload, content_type="application/json", secure=True)
        assert response.status_code == status
        body = response.json()
        assert set(body) == set(schemas["IngestResponse"]["required"])
        assert set(body["risk"]) == set(schemas["Risk"]["required"])
    response = reader.get(READ, secure=True)
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"] and "Authorization" in response["Vary"]
    page = response.json()
    assert set(page) == set(schemas["TradePage"]["required"])
    assert page["next_cursor"] is None
    (item,) = page["items"]
    assert set(item) == set(schemas["HistoryItem"]["required"])
    assert item == {**body, "exchange_id": "binance", "trade_id": "trade-001"}
    assert all(isinstance(item[key], str) for key in ("price", "quantity", "notional"))
    assert isinstance(item["risk"]["risk_score"], str)
    for url, method, statuses in [
        (READ, "get", {200, 400, 401, 403, 405, 429, 503}),
        (WRITE, "post", {200, 201, 401, 403, 405, 409, 413, 422, 429, 503}),
    ]:
        assert set(map(int, SPEC["paths"][url][method]["responses"])) == statuses


def test_tenants_and_scope_bound_cursor(reader, records):
    beta = Client(headers={"Authorization": "Bearer beta-sandbox-token"})
    page = reader.get(READ, {"limit": 1}, secure=True).json()
    assert {x["exchange_id"] for x in beta.get(READ, secure=True).json()["items"]} == {"other"}
    assert reader.get(READ, {"exchange_id": "other"}, secure=True).status_code == 403
    cursor = page["next_cursor"]
    for query in ({"side": "BUY", "cursor": cursor}, {"cursor": cursor + "x"}):
        assert reader.get(READ, query, secure=True).status_code == 400
    assert beta.get(READ, {"cursor": cursor}, secure=True).status_code == 400


def test_policy_change_invalidates_cursor(reader, records, monkeypatch):
    page = reader.get(READ, {"limit": 1}, secure=True).json()
    updated = json.loads(os.environ["NOVA_ACCESS_POLICY"])
    updated["tenants"]["alpha"]["exchanges"] = ["kraken"]
    monkeypatch.setenv("NOVA_ACCESS_POLICY", json.dumps(updated))
    assert reader.get(READ, {"cursor": page["next_cursor"]}, secure=True).status_code == 400
    assert [r["exchange_id"] for r in reader.get(READ, secure=True).json()["items"]] == ["kraken"]


def test_keyset_ties_and_live_insert(reader, records, trade_payload):
    expected = list(Trade.objects.exclude(exchange_id="other").order_by("-id").values_list("pk", flat=True))
    first = reader.get(READ, {"limit": 2}, secure=True).json()
    IngestTradeService().persist(TradeSchemaIn.model_validate(trade_payload))
    last = reader.get(READ, {"cursor": first["next_cursor"]}, secure=True).json()
    assert last["next_cursor"] is None
    assert [row["id"] for row in first["items"] + last["items"]] == list(map(str, expected))
    filtered = reader.get(READ, {"exchange_id": "kraken", "symbol": "SOL/USDT", "side": "SELL"}, secure=True).json()
    assert [row["trade_id"] for row in filtered["items"]] == ["3"]
    assert reader.get(READ, {"symbol": "BTC/USDC"}, secure=True).json() == {"items": [], "next_cursor": None}


@pytest.mark.parametrize(
    "raw",
    ["limit=0", "limit=101", "limit=1&limit=2", "symbol=x", "other=1", "cursor=", "side=BUY%00", "exchange_id=%00"],
)
def test_bad_queries(reader, raw):
    res = reader.get(READ + "?" + raw, secure=True)
    assert res.status_code == 400 and res.json() == {"error": "Invalid query"}


def test_expired_cursor(reader, records, monkeypatch):
    monkeypatch.setattr(signing.TimestampSigner, "timestamp", lambda self: "1")
    cursor = reader.get(READ, {"limit": 1}, secure=True).json()["next_cursor"]
    assert reader.get(READ, {"cursor": cursor}, secure=True).status_code == 400


def test_no_legacy_read_or_wrong_scope(reader, monkeypatch):
    assert reader.get(READ).status_code == 403
    assert Client().get(READ, secure=True).status_code == 401
    assert reader.post(READ, secure=True).status_code == 405
    policy(monkeypatch, ["trades:write"])
    assert reader.get(READ, secure=True).status_code == 403
    monkeypatch.delenv("NOVA_ACCESS_POLICY")
    assert reader.get(READ, secure=True).status_code == 401


def test_tenant_quota(reader, monkeypatch):
    policy(monkeypatch, limit=1)
    monkeypatch.setattr("trades.api.security.time", lambda: 12345678)
    assert reader.get(READ, secure=True).status_code == 200
    res = reader.get(READ, secure=True)
    assert res.status_code == 429 and int(res["Retry-After"]) > 0


def test_unavailable_storage(reader, monkeypatch):
    def offline(self):
        raise OperationalError("private")

    monkeypatch.setattr(QuerySet, "_fetch_all", offline)
    res = reader.get(READ, secure=True)
    assert res.status_code == 503 and res.json() == {"error": "Trade storage unavailable"}
