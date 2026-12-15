"""An accepted trade and its original risk assessment are one transaction."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import AsyncClient

from trades.models import RiskDecision, Trade
from trades.schemas.requests import TradeSchemaIn
from trades.services.bulk_ingestor import BulkIngestorService
from trades.services.ingest_trade import IngestTradeService, TradeConflictError
from trades.services.risk_engine import RiskEngineService
from trades.telemetry import span

pytestmark = pytest.mark.django_db(transaction=True)
URL = "/api/v1/trades/ingest/"


async def test_http_snapshot_and_replay_preserve_original_decision(
    trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    client = AsyncClient()
    payload = {**trade_payload, "price": "200.000000001", "quantity": "10000.000000001"}
    headers = {**auth_headers, "X-Correlation-ID": "first-request-01"}
    first = await client.post(URL, payload, content_type="application/json", headers=headers)
    assert first.status_code == 201
    decision = await RiskDecision.objects.aget(trade__id=first.json()["id"])
    assert decision.correlation_id == first.headers["X-Correlation-ID"] == "first-request-01"
    assert decision.created_at.tzinfo is not None
    assert decision.inputs == {
        "symbol": "SOL/USDT",
        "side": "BUY",
        "price": "200.000000001",
        "quantity": "10000.000000001",
        "notional": "2000000.000010200000000001",
        "quote_currency": "USDT",
    }
    assert decision.thresholds == {
        "notional_gt": "1000000",
        "notional_points": "60",
        "quantity_gt": "10000",
        "quantity_points": "40",
        "high_risk_gte": "50",
    }
    assert decision.rules_version == "nominal-v1"
    assert decision.risk_score == Decimal("100")
    assert decision.is_high_risk
    assert decision.reason == "Large trade volume; Suspicious qty"
    assert decision.reason == first.json()["risk"]["reason"]
    headers["X-Correlation-ID"] = "second-request-02"
    with patch.object(RiskEngineService, "assess_trade_risk", side_effect=AssertionError("unexpected recalculation")):
        replay = await client.post(URL, payload, content_type="application/json", headers=headers)
        conflict = await client.post(URL, {**payload, "price": "1"}, content_type="application/json", headers=headers)
    assert replay.status_code == 200
    assert replay.headers["X-Correlation-ID"] == "second-request-02"
    assert conflict.status_code == 409
    original = await RiskDecision.objects.aget()
    assert (original.pk, original.correlation_id, original.created_at) == (
        decision.pk,
        decision.correlation_id,
        decision.created_at,
    )


async def test_generated_correlation_reaches_audit(trade_payload: dict[str, str], auth_headers: dict[str, str]) -> None:
    response = await AsyncClient().post(URL, trade_payload, content_type="application/json", headers=auth_headers)
    assert response.status_code == 201
    decision = await RiskDecision.objects.aget()
    assert decision.correlation_id == response.headers["X-Correlation-ID"]
    assert 1 <= len(decision.correlation_id) <= 64
    assert decision.risk_score == Decimal("0")
    assert not decision.is_high_risk and decision.reason is None


async def test_audit_write_error_aborts_ingestion(trade_payload: dict[str, str], auth_headers: dict[str, str]) -> None:
    with patch.object(RiskDecision.objects, "create", side_effect=OperationalError("audit write failed")):
        response = await AsyncClient().post(URL, trade_payload, content_type="application/json", headers=auth_headers)
    assert response.status_code == 503
    assert await Trade.objects.acount() == await RiskDecision.objects.acount() == 0


async def test_bulk_decisions_follow_batch_commit_and_rollback(trade_payload: dict[str, str]) -> None:
    bulk = BulkIngestorService()
    first = TradeSchemaIn.model_validate(trade_payload)
    second = TradeSchemaIn.model_validate({**trade_payload, "trade_id": "second"})
    conflict = TradeSchemaIn.model_validate({**trade_payload, "price": "99"})
    with pytest.raises(TradeConflictError):
        await bulk.bulk_insert_trades([first, second, conflict])
    assert await Trade.objects.acount() == await RiskDecision.objects.acount() == 0
    with span("worker", correlation="batch-234"):
        await bulk.bulk_insert_trades([first, second, first])
    assert await Trade.objects.acount() == await RiskDecision.objects.filter(correlation_id="batch-234").acount() == 2


def test_decision_records_the_actual_engine_threshold(trade_payload: dict[str, str]) -> None:
    class AlternateEngine(RiskEngineService):
        RULES_VERSION = "test-v2"
        MAX_SINGLE_TRADE_NOTIONAL = Decimal("1000")

    row, created = IngestTradeService(AlternateEngine()).persist(TradeSchemaIn.model_validate(trade_payload))
    assert created
    snapshot = RiskDecision.objects.get(trade=row)
    assert snapshot.thresholds["notional_gt"] == "1000"
    assert snapshot.rules_version == "test-v2"
    assert snapshot.risk_score == row.risk_score == Decimal("60")
    assert snapshot.is_high_risk == row.is_high_risk is True


def test_historical_replay_does_not_invent_missing_decisions(trade_payload: dict[str, str]) -> None:
    data = TradeSchemaIn.model_validate(trade_payload)
    historical = Trade.objects.create(
        **data.model_dump(), notional=Decimal("1577.625"), quote_currency="USDT", risk_score=Decimal("30")
    )
    with patch.object(RiskEngineService, "assess_trade_risk", side_effect=AssertionError("unexpected backfill")):
        row, created = IngestTradeService().persist(data)
    assert not created
    assert row.pk == historical.pk and row.risk_score == Decimal("30")
    assert not RiskDecision.objects.exists()


def test_only_one_snapshot_and_no_orm_instance_mutations(trade_payload: dict[str, str]) -> None:
    row, _ = IngestTradeService().persist(TradeSchemaIn.model_validate(trade_payload))
    decision = RiskDecision.objects.get(trade=row)
    decision.risk_score = Decimal("87")
    with pytest.raises(ValueError, match="append-only"):
        decision.save()
    with pytest.raises(ValueError, match="append-only"):
        decision.delete()
    with pytest.raises(ProtectedError):
        row.delete()
    with pytest.raises(IntegrityError), transaction.atomic():
        RiskDecision(
            trade=row,
            inputs=decision.inputs,
            thresholds=decision.thresholds,
            rules_version="replacement",
            risk_score=Decimal("87"),
            is_high_risk=True,
            correlation_id="replacement",
        ).save()
    decision.refresh_from_db()
    assert decision.risk_score == Decimal("0")


@pytest.mark.postgresql
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE trades_riskdecision SET risk_score = 87 WHERE trade_id = %s",
        "DELETE FROM trades_riskdecision WHERE trade_id = %s",
    ],
)
def test_postgresql_guards_against_direct_sql(trade_payload: dict[str, str], statement: str) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL trigger and privileges")
    row, _ = IngestTradeService().persist(TradeSchemaIn.model_validate(trade_payload))
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(statement, [row.pk])
    assert RiskDecision.objects.get(trade=row).risk_score == Decimal("0")
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*)
              FROM pg_class AS tbl CROSS JOIN LATERAL aclexplode(tbl.relacl) AS acl
             WHERE tbl.oid = 'trades_riskdecision'::regclass
               AND acl.grantee <> tbl.relowner AND acl.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')
            """
        )
        assert cursor.fetchone() == (0,)


@pytest.mark.postgresql
def test_concurrent_ingestion_assesses_only_the_winner(trade_payload: dict[str, str]) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent event uniqueness requires PostgreSQL")
    data = TradeSchemaIn.model_validate(trade_payload)
    service = IngestTradeService()
    barrier = Barrier(3)

    def deliver() -> bool:
        try:
            barrier.wait(timeout=5)
            return service.persist(data)[1]
        finally:
            connections.close_all()

    with patch.object(
        service.risk_service, "assess_trade_risk", wraps=service.risk_service.assess_trade_risk
    ) as assess:
        with ThreadPoolExecutor(max_workers=3) as executor:
            attempts = [executor.submit(deliver) for _ in range(3)]
            assert sum(attempt.result(timeout=15) for attempt in attempts) == 1
        assert assess.call_count == 1
    assert Trade.objects.count() == RiskDecision.objects.count() == 1


@pytest.mark.postgresql
async def test_pg_shortcut_keeps_v1_replay_risk_and_response(settings, trade_payload, auth_headers):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL insert path")
    settings.NOVA_PG_INSERT = True
    client = AsyncClient()
    event = trade_payload | {"price": "123.40", "quantity": "2.50"}

    async def request(data):
        return await client.post(URL, data, content_type="application/json", headers=auth_headers)

    r = await request(event)
    assert r.status_code == 201
    assert r.json()["price"] == "123.40" and r.json()["quantity"] == "2.50"
    assert (await request(event)).status_code == 200
    assert (await request(event | {"quantity": "3.00"})).status_code == 409
    assert await RiskDecision.objects.acount() == 1
    assert await Trade.objects.acount() == 1
