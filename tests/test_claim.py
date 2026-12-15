"""PostgreSQL insert-first ingestion. Race tests use distinct Django connections."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import IntegrityError, NotSupportedError, connection, connections, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from trades.models import OutboxEvent, RiskDecision, Trade
from trades.schemas.requests import TradeSchemaIn
from trades.services.claim import claim
from trades.services.ingest_trade import IngestTradeService, TradeConflictError

pytestmark = [pytest.mark.postgresql, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def event(trade_payload: dict[str, str]) -> TradeSchemaIn:
    if connection.vendor != "postgresql":
        pytest.skip("INSERT/RETURNING is an optional PostgreSQL path")
    return TradeSchemaIn.model_validate(trade_payload)


def test_requires_an_outer_transaction(event: TradeSchemaIn) -> None:
    with pytest.raises(RuntimeError, match="claim_requires_transaction"):
        claim(event)
    with patch.object(connection, "vendor", "sqlite"), pytest.raises(NotSupportedError):
        claim(event)
    assert not Trade.objects.exists()


def test_one_statement_insert_and_exact_values(event: TradeSchemaIn) -> None:
    largest = Decimal("99999999999.999999999")
    event = event.model_copy(update={"price": largest, "quantity": largest, "trade_id": "venue's-event"})
    with transaction.atomic():
        start = timezone.now()
        with CaptureQueriesContext(connection) as captured:
            trade, created = claim(event)
        assert created and len(captured) == 1 and "ON CONFLICT" in captured.captured_queries[0]["sql"]
        assert start <= trade.created_at <= timezone.now()
        assert trade.price == trade.quantity == largest
        assert trade.notional == Decimal("9999999999999999999800.000000000000000001")
        assert trade.quote_currency == "USDT" and trade.pnl is None
        assert trade.risk_score == 0 and trade.risk_reason is None and not trade.is_high_risk
        assert not trade.get_deferred_fields()
        with CaptureQueriesContext(connection) as replay_queries:
            replay, created = claim(event)
        assert not created and len(replay_queries) == 2
        assert replay.pk == trade.pk and replay.created_at == trade.created_at
        for field in Trade._meta.concrete_fields:
            assert getattr(trade, field.attname) == getattr(replay, field.attname)
        independent, created = claim(event.model_copy(update={"exchange_id": "second"}))
        assert created and independent.pk != trade.pk


def test_initial_representation_matches_get_or_create(event: TradeSchemaIn) -> None:
    short = event.model_copy(update={"price": Decimal("150.25"), "quantity": Decimal("10.5")})
    with override_settings(NOVA_PG_INSERT=False):
        standard, _ = IngestTradeService().persist(short)
    with override_settings(NOVA_PG_INSERT=True):
        initial, created = IngestTradeService().persist(short.model_copy(update={"trade_id": "fast"}))
    assert created
    for field in ("price", "quantity", "notional", "risk_score"):
        assert str(getattr(initial, field)) == str(getattr(standard, field))
    assert (str(initial.price), str(initial.quantity), str(initial.notional), str(initial.risk_score)) == (
        "150.25",
        "10.5",
        "1577.625",
        "0",
    )


def test_constraints_are_not_silently_ignored(event: TradeSchemaIn) -> None:
    # Simulate invalid internal data bypassing the HTTP validator.
    with pytest.raises(IntegrityError), transaction.atomic():
        claim(event.model_copy(update={"quantity": Decimal("-1")}))
    assert not Trade.objects.exists()


def test_conflict_keeps_original_and_audit(event: TradeSchemaIn) -> None:
    with override_settings(NOVA_PG_INSERT=True), CaptureQueriesContext(connection) as queries:
        service = IngestTradeService()
        first, created = service.persist(event)
        assert created
        assert any("ON CONFLICT" in statement["sql"] for statement in queries.captured_queries)
        with pytest.raises(TradeConflictError) as exc:
            service.persist(event.model_copy(update={"side": "SELL"}))
    assert exc.value.trade.pk == first.pk
    assert Trade.objects.get().side == "BUY" and RiskDecision.objects.count() == 1


def test_rollback_releases_event_key_and_audit(event: TradeSchemaIn) -> None:
    with override_settings(NOVA_PG_INSERT=True):
        service = IngestTradeService()
        with patch("trades.services.ingest_trade.enqueue", side_effect=RuntimeError("rollback")):
            with pytest.raises(RuntimeError, match="rollback"):
                service.persist(event)
        assert not Trade.objects.exists() and not RiskDecision.objects.exists()
        _, created = service.persist(event)
        assert created and RiskDecision.objects.count() == 1


def test_concurrent_insert_returns_committed_winner_with_one_audit_and_outbox(event: TradeSchemaIn) -> None:
    event = event.model_copy(update={"quantity": Decimal("12000")})
    start = Barrier(4, timeout=15)

    def run(_: int) -> tuple[Trade, bool]:
        try:
            start.wait()
            return IngestTradeService().persist(event)
        finally:
            connections.close_all()

    with override_settings(NOVA_PG_INSERT=True, NOVA_OUTBOX_ENABLED=True, NOVA_OUTBOX_CAPACITY=10):
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(run, range(4)))
    assert sum(created for _, created in outcomes) == 1
    assert len({(trade.id, trade.created_at) for trade, _ in outcomes}) == 1
    assert all(trade.risk_score == 100 and trade.is_high_risk for trade, _ in outcomes)
    assert Trade.objects.count() == RiskDecision.objects.count() == OutboxEvent.objects.count() == 1
