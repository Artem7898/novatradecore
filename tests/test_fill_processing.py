"""The opt-in feed is one transaction, including the shadow evaluation and outbox."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, RequestFactory

from trades.api.v1 import ingest_sync
from trades.models import FillRecord, LedgerBook, LedgerEntry, OutboxEvent, Position, RiskDecision, ShadowState, Trade
from trades.schemas.fills import AccountedTrade, load_fill_policy
from trades.schemas.ledger import Movement
from trades.services.ingest_trade import IngestTradeService
from trades.services.ledger import post
from trades.services.risk_v2 import Observation, backtest

URL = "/api/v1/trades/ingest/"
ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def config():
    return {
        "exchanges": {"binance": {"tenant": "desk", "account": "spot", "method": "FIFO"}},
        "limits": json.loads((ROOT / "infra/risk/limits-v2.0.0.json").read_text()),
        "history": json.loads((ROOT / "infra/risk/revisions.json").read_text()),
    }


@pytest.fixture
def feed(config, tmp_path, monkeypatch, settings, auth_headers):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(config))
    settings.NOVA_FILL_POLICY = load_fill_policy(str(path))
    monkeypatch.setenv(
        "NOVA_ACCESS_POLICY",
        json.dumps(
            {
                "tenants": {"desk": {"exchanges": ["binance", "other"], "limit": 100}},
                "clients": {"test-client": {"tenant": "desk", "scopes": ["trades:write"]}},
            }
        ),
    )
    client = Client(headers=auth_headers)
    return lambda event: client.post(URL, event, content_type="application/json", secure=True)


@pytest.fixture
def buy(trade_payload):
    return {
        **trade_payload,
        "price": "100",
        "quantity": "2",
        "fill": {
            "timestamp_s": 100,
            "fx_timestamp_s": 99,
            "fx_source": "test",
            "fx_usd": "0.97",
            "equity_before_usd": "10000",
            "equity_after_usd": "10000",
            "before": "0",
            "after": "2",
            "fee_quote": "1",
        },
    }


def test_policy_requires_registered_rules_and_isolated_books(config, tmp_path):
    path = tmp_path / "invalid.json"
    assert load_fill_policy(None) is None
    for value in (
        '{"exchanges":1,"exchanges":2}',
        json.dumps({**config, "limits": {**config["limits"], "max_quantity": "80"}}),
        json.dumps({**config, "exchanges": dict.fromkeys(["one", "two"], config["exchanges"]["binance"])}),
    ):
        path.write_text(value)
        with pytest.raises(ImproperlyConfigured, match="NOVA_FILL_POLICY_FILE"):
            load_fill_policy(str(path))


def test_default_contract_rejects_new_fields(buy, auth_headers):
    assert Client(headers=auth_headers).post(URL, buy, content_type="application/json").status_code == 422
    assert not Trade.objects.exists()


def test_idempotency_posting_and_shadow_parity(feed, buy, settings):
    settings.NOVA_OUTBOX_ENABLED = True
    first = feed(buy)
    assert first.status_code == 201 and not first.json()["risk"]["is_high_risk"]
    replay = feed({**buy, "fill": {**buy["fill"], "fee_quote": "1.00"}})
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    assert FillRecord.objects.get().decision["pre"]["reasons"] == ["depeg_bps"]
    assert FillRecord.objects.get().decision["post"]["action"] == "breach"
    assert Position.objects.get().cost == Decimal("194")
    assert OutboxEvent.objects.count() == RiskDecision.objects.count() == LedgerEntry.objects.count() == 1
    assert feed({**buy, "fill": {**buy["fill"], "fee_quote": "2"}}).status_code == 409
    sale = {
        **buy,
        "trade_id": "sale",
        "price": "120",
        "side": "SELL",
        "quantity": "1",
        "fill": {**buy["fill"], "timestamp_s": 101, "before": "2", "after": "1", "fx_usd": "1"},
    }
    assert feed(sale).status_code == 201
    assert feed(buy).status_code == 200
    position = Position.objects.get()
    assert position.quantity == 1 and position.cost == 97
    assert position.realized == Decimal("21.03")
    rows = list(FillRecord.objects.order_by("entry__sequence"))
    assert len(rows) == 2 and ShadowState.objects.get().sequence == 2
    assert ShadowState.objects.get().snapshot["count"] == 2
    observations = [Observation.model_validate(r.context["observation"]) for r in rows]
    reference = backtest(settings.NOVA_FILL_POLICY.limits, observations, [])
    for row, expected in zip(rows, reference["decisions"], strict=True):
        assert row.entry.event_id == f"trade:{row.trade.pk}"
        assert row.decision["policy_sha256"] == reference["policy_sha256"]
        for key in ("decision_sha256", "pre", "post"):
            assert row.decision[key] == expected[key]


@pytest.mark.parametrize(
    "changes",
    [
        {"before": "1", "after": "3"},
        {"after": "1"},
        {"fee_quote": -1},
        {"fx_timestamp_s": 101},
        {"account": "other"},
        {"fx_usd": "0"},
    ],
)
def test_bad_context_is_atomic(feed, buy, changes):
    assert feed({**buy, "fill": {**buy["fill"], **changes}}).status_code == 422
    for model in (Trade, RiskDecision, LedgerBook, Position, LedgerEntry, FillRecord, ShadowState, OutboxEvent):
        assert not model.objects.exists()


def test_enrollment_cannot_be_bypassed(feed, buy, trade_payload, monkeypatch):
    assert feed(trade_payload).status_code == 422
    assert feed({**buy, "exchange_id": "other"}).status_code == 422
    assert not Trade.objects.exists()
    assert feed({**trade_payload, "exchange_id": "other"}).status_code == 201
    assert not LedgerEntry.objects.exists()
    monkeypatch.delenv("NOVA_ACCESS_POLICY")
    assert feed(buy).status_code == 403


def test_late_event_and_outbox_failure_roll_back_all_writes(feed, buy, settings):
    settings.NOVA_OUTBOX_ENABLED = True
    settings.NOVA_OUTBOX_CAPACITY = 1
    assert feed(buy).status_code == 201
    second = {**buy, "trade_id": "next", "fill": {**buy["fill"], "before": "2", "after": "4", "timestamp_s": 99}}
    assert feed(second).status_code == 422
    second["fill"]["timestamp_s"] = 110
    assert feed(second).status_code == 503
    assert Position.objects.get().quantity == 2 and ShadowState.objects.get().sequence == 1
    assert Trade.objects.count() == FillRecord.objects.count() == LedgerEntry.objects.count() == 1


def test_synchronous_worker(feed, auth_headers, buy):
    def send(event):
        return ingest_sync(
            RequestFactory(headers=auth_headers).post(URL, event, content_type="application/json", secure=True)
        )

    assert send({**buy, "symbol": "SOL/USD"}).status_code == 422
    assert send(buy).status_code == 201
    assert send(buy).status_code == 200
    assert FillRecord.objects.count() == 1


@pytest.mark.postgresql
def test_concurrent_replay_and_audit_guard(feed, settings, buy):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL claims, locks and triggers")
    settings.NOVA_PG_INSERT = True
    event = AccountedTrade.model_validate(buy)
    barrier = Barrier(4, timeout=10)

    def submit(_):
        try:
            barrier.wait()
            return IngestTradeService().persist(event)[1]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(submit, range(4))) == 1
    assert FillRecord.objects.count() == LedgerEntry.objects.count() == 1
    assert ShadowState.objects.get().snapshot["count"] == 1
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        FillRecord.objects.update(decision={})


def test_managed_book_and_incomplete_state_fail_closed(feed, buy):
    assert feed(buy).status_code == 201
    entry = LedgerEntry.objects.get()
    with pytest.raises(ValueError, match="book_managed_by_ingestion"):
        post("spot", "FIFO", [Movement.model_validate(entry.payload)])
    ShadowState.objects.update(snapshot={})
    assert feed({**buy, "trade_id": "next", "fill": {**buy["fill"], "before": "2", "after": "4"}}).status_code == 503
    assert Position.objects.get().quantity == 2 and Trade.objects.count() == 1


def test_legacy_history_is_not_reposted(feed, buy, settings):
    policy = settings.NOVA_FILL_POLICY
    settings.NOVA_FILL_POLICY = None
    old = {k: v for k, v in buy.items() if k != "fill"}
    assert feed(old).status_code == 201
    settings.NOVA_FILL_POLICY = policy
    assert feed(old).status_code == 200
    assert feed(buy).status_code == 409
    assert not FillRecord.objects.exists() and not LedgerBook.objects.exists()


def test_renaming_book_cannot_reset_risk(feed, buy, settings):
    assert feed(buy).status_code == 201
    initial = settings.NOVA_FILL_POLICY
    new_route = initial.exchanges["binance"].model_copy(update={"account": "new-book"})
    settings.NOVA_FILL_POLICY = initial.model_copy(update={"exchanges": {"binance": new_route}})
    assert feed({**buy, "trade_id": "second"}).status_code == 422
    assert LedgerBook.objects.get().account == "spot"
    assert Trade.objects.count() == LedgerEntry.objects.count() == ShadowState.objects.get().sequence == 1


def test_unenrolled_context_cannot_emit_conflict(feed, buy, trade_payload, settings):
    settings.NOVA_OUTBOX_ENABLED = True
    assert feed({**trade_payload, "exchange_id": "other"}).status_code == 201
    assert feed({**buy, "exchange_id": "other"}).status_code == 422
    assert OutboxEvent.objects.get().kind == "trade.accepted"


def test_risk_comparison_is_commit_only_and_replay_safe(feed, buy, monkeypatch):
    from django.core.management import call_command

    from trades import telemetry

    monkeypatch.setattr(telemetry, "_REG", telemetry.Registry())
    event = AccountedTrade.model_validate(buy)
    service = IngestTradeService()
    with transaction.atomic():
        service.persist(event)
        assert "novatrade_risk_comparisons_total 0" in telemetry.metrics_text()
        transaction.set_rollback(True)
    assert not FillRecord.objects.exists()
    assert "novatrade_risk_comparisons_total 0" in telemetry.metrics_text()
    assert feed(buy).status_code == 201
    assert feed(buy).status_code == 200
    counters = telemetry.metrics_text().splitlines()
    assert "novatrade_risk_comparisons_total 1" in counters
    assert "novatrade_risk_v1_only_total 0" in counters
    assert "novatrade_risk_v2_only_total 1" in counters
    assert json.loads(call_command("compare_risk")) == [
        dict(
            v1="nominal-v1",
            v2="risk-v2.0.0",
            policy_sha256=FillRecord.objects.get().decision["policy_sha256"],
            comparisons=1,
            v1_only=0,
            v2_only=1,
            both=0,
            reviews=0,
        )
    ]
