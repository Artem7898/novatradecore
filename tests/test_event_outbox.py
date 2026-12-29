"""Atomic enqueue, replay safety, consumer failures and real Redis Streams delivery."""

import json
import os
from io import StringIO
from typing import Any
from unittest.mock import Mock, call, patch
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import AsyncClient, override_settings
from django.utils import timezone
from redis.exceptions import ConnectionError as BrokerError

from trades.management.commands import event_worker
from trades.models import EventNotification, OutboxEvent, RiskDecision, Trade
from trades.schemas.requests import TradeSchemaIn
from trades.services.bulk_ingestor import BulkIngestorService
from trades.services.events import broker, consume, publish_one, pump, replay, stream_key
from trades.services.ingest_trade import IngestTradeService, TradeConflictError
from trades.telemetry import span

pytestmark = pytest.mark.django_db(transaction=True)
URL = "/api/v1/trades/ingest/"


@pytest.fixture(autouse=True)
def enable(settings: Any) -> None:
    settings.NOVA_OUTBOX_ENABLED = True
    settings.NOVA_OUTBOX_NAMESPACE = "test-" + uuid4().hex
    settings.NOVA_OUTBOX_MAX_ATTEMPTS = 2


def seed(payload: dict[str, str]) -> OutboxEvent:
    with span("worker", correlation="batch-01"):
        IngestTradeService().persist(TradeSchemaIn.model_validate(payload))
    return OutboxEvent.objects.get()


def test_feature_disabled_and_worker_guard(trade_payload: dict[str, str]) -> None:
    with override_settings(NOVA_OUTBOX_ENABLED=False):
        IngestTradeService().persist(TradeSchemaIn.model_validate(trade_payload))
        with pytest.raises(CommandError):
            call_command("event_worker", "--once")
    assert not OutboxEvent.objects.exists()
    assert Trade.objects.count() == RiskDecision.objects.count() == 1


@pytest.mark.parametrize("limit", [0, 501])
def test_worker_rejects_bad_limit_before_opening_a_stream(limit: int) -> None:
    with patch.object(event_worker, "broker") as factory, pytest.raises(CommandError, match="--limit"):
        call_command("event_worker", "--once", "--limit", str(limit))
    factory.assert_not_called()


def test_worker_reports_missing_dead_letter_and_invalid_broker() -> None:
    with pytest.raises(CommandError, match="No matching dead letter"):
        call_command("event_worker", "--replay", str(uuid4()))
    with override_settings(NOVA_OUTBOX_REDIS_URL=""), pytest.raises(CommandError, match="Invalid event broker"):
        call_command("event_worker", "--once")


def test_worker_once_delivers_and_closes_stream(trade_payload: dict[str, str]) -> None:
    row = seed(trade_payload)
    stream = Mock()
    stream.execute_command.side_effect = [
        "1-0",  # XADD
        "OK",  # XGROUP CREATE
        ["0-0", []],  # XAUTOCLAIM
        [[stream_key(), [("1-0", {"event_id": str(row.event_id)})]]],
        1,  # XACK
        1,  # XDEL
    ]
    out = StringIO()
    with patch.object(event_worker, "broker", return_value=stream):
        call_command("event_worker", "--once", "--limit", "1", stdout=out)
    assert json.loads(out.getvalue()) == {"processed": 1, "acknowledged": 1, "backlog": 0, "dead": 0}
    assert EventNotification.objects.get().event_id == row.event_id
    assert stream.execute_command.call_args_list[-2:] == [
        call("XACK", stream_key(), "inbox", "1-0"),
        call("XDEL", stream_key(), "1-0"),
    ]
    stream.close.assert_called_once_with()


def test_worker_once_surfaces_outage_without_leaking_details() -> None:
    stream = Mock()
    stream.execute_command.side_effect = BrokerError("internal detail")
    with (
        patch.object(event_worker, "broker", return_value=stream),
        pytest.raises(CommandError, match="^Event store or broker unavailable$"),
    ):
        call_command("event_worker", "--once")
    stream.close.assert_called_once_with()


def test_worker_retries_after_outage_and_sleeps_only_when_idle() -> None:
    stream = Mock()
    errors = StringIO()
    steps = [
        OperationalError("internal detail"),
        {"processed": 1, "acknowledged": 0},
        {"processed": 0, "acknowledged": 1},
        {"processed": 0, "acknowledged": 0},
        KeyboardInterrupt(),
    ]
    with (
        patch.object(event_worker, "broker", return_value=stream),
        patch.object(event_worker, "pump", side_effect=steps) as deliver,
        patch.object(event_worker.time, "sleep") as sleep,
        patch.object(event_worker, "close_old_connections") as cleanup,
        pytest.raises(KeyboardInterrupt),
    ):
        call_command("event_worker", "--limit", "500", stderr=errors)
    assert deliver.call_args_list == [call(stream, 500)] * len(steps)
    assert sleep.call_args_list == [call(2), call(1)]
    assert errors.getvalue().strip() == "event_worker_unavailable"
    assert cleanup.call_count == len(steps) + 1
    stream.close.assert_called_once_with()


def test_outbox_failure_rolls_back_trade_and_risk(trade_payload: dict[str, str]) -> None:
    with (
        patch.object(OutboxEvent.objects, "create", side_effect=OperationalError("test")),
        pytest.raises(OperationalError),
    ):
        IngestTradeService().persist(TradeSchemaIn.model_validate(trade_payload))
    assert Trade.objects.count() == RiskDecision.objects.count() == OutboxEvent.objects.count() == 0


async def test_bulk_failure_leaves_no_events(trade_payload: dict[str, str]) -> None:
    batch = [TradeSchemaIn.model_validate(trade_payload), TradeSchemaIn.model_validate({**trade_payload, "price": "3"})]
    with pytest.raises(TradeConflictError):
        await BulkIngestorService().bulk_insert_trades(batch)
    assert await OutboxEvent.objects.acount() == 0


async def test_conflict_is_committed_after_rollback_and_deduplicated(
    trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    client = AsyncClient()
    for price, code in [("123456", "201"), ("123456.0", "200"), ("1", "409"), ("1.000", "409")]:
        response = await client.post(
            URL,
            {**trade_payload, "price": price},
            headers={**auth_headers, "X-Correlation-ID": "post-" + code},
            content_type="application/json",
        )
        assert response.status_code == int(code)
    assert await OutboxEvent.objects.acount() == 2
    event = await OutboxEvent.objects.aget(kind="trade.conflict")
    assert event.correlation_id == "post-409"
    high = await OutboxEvent.objects.aget(kind="risk.high")
    assert high.correlation_id == "post-201"
    assert high.payload["is_high_risk"] is True
    assert set(high.payload) == {"trade_id", "is_high_risk", "risk_score"}
    assert event.payload["trade_id"] == high.payload["trade_id"]
    assert await RiskDecision.objects.acount() == await Trade.objects.acount() == 1


async def test_capacity_rejects_new_writes_but_allows_replays(
    trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    client = AsyncClient()
    with override_settings(NOVA_OUTBOX_CAPACITY=1):
        for changes, code in [({}, 201), ({}, 200), ({"price": "22"}, 503), ({"trade_id": "second"}, 503)]:
            response = await client.post(
                URL, {**trade_payload, **changes}, headers=auth_headers, content_type="application/json"
            )
            assert response.status_code == code
            if code == 503:
                assert response.headers["Retry-After"] == "1"
    assert (
        await OutboxEvent.objects.acount() == await RiskDecision.objects.acount() == await Trade.objects.acount() == 1
    )


def test_broker_failure_dead_letter_and_operator_replay(trade_payload: dict[str, str]) -> None:
    row = seed(trade_payload)
    stream = Mock()
    stream.execute_command.side_effect = BrokerError("transport unavailable")
    assert publish_one(stream)
    row.refresh_from_db()
    assert row.state == "pending" and row.attempts == 1 and row.next_attempt_at > timezone.now()
    assert not publish_one(stream)
    OutboxEvent.objects.update(next_attempt_at=timezone.now())
    assert publish_one(stream)
    row.refresh_from_db()
    assert row.state == "dead" and row.last_error == "publish_failed"
    out = StringIO()
    call_command("event_worker", "--dead", stdout=out)
    assert str(row.event_id) in out.getvalue()
    assert "transport unavailable" not in out.getvalue()
    call_command("event_worker", "--replay", str(row.event_id), stdout=out)
    assert not replay(row.event_id)
    assert publish_one(Mock())
    consume(row.event_id)
    consume(row.event_id)
    assert EventNotification.objects.get().event_id == row.event_id
    assert not replay(row.event_id)


def test_consumer_failure_rollback_retry_and_idempotency(trade_payload: dict[str, str]) -> None:
    row = seed(trade_payload)
    assert publish_one(Mock())
    with patch.object(EventNotification.objects, "get_or_create", side_effect=OperationalError("unavailable")):
        consume(row.event_id)
    assert not EventNotification.objects.exists()
    row.refresh_from_db()
    assert row.state == "pending" and row.last_error == "consumer_failed"
    OutboxEvent.objects.update(next_attempt_at=timezone.now())
    assert publish_one(Mock())
    consume(row.event_id)
    consume(row.event_id)
    notice = EventNotification.objects.get()
    assert notice.kind == "trade.accepted"
    assert notice.correlation_id == row.correlation_id == "batch-01"
    assert notice.traceparent.split("-")[1] == row.traceparent.split("-")[1]


def test_lost_messages_redrive_until_ack_timeout(trade_payload: dict[str, str]) -> None:
    row = seed(trade_payload)
    for _ in range(3):
        OutboxEvent.objects.update(next_attempt_at=timezone.now())
        assert publish_one(Mock())
    row.refresh_from_db()
    assert row.state == "dead" and row.last_error == "ack_timeout" and row.attempts == 2
    consume(row.event_id)
    assert not EventNotification.objects.exists()


@pytest.mark.integration
def test_real_stream_delivery_duplicate_and_pending_reclaim(trade_payload: dict[str, str]) -> None:
    url = os.getenv("TEST_REDIS_URL")
    if not url and os.getenv("TEST_DATABASE_ENGINE") == "postgresql":
        url = os.getenv("REDIS_URL")
    if not url:
        pytest.skip("Dedicated test Redis required")
    with override_settings(NOVA_OUTBOX_REDIS_URL=url, NOVA_OUTBOX_ACK_SECONDS=1):
        stream = broker()
        key = stream_key()
        row = seed(trade_payload)
        try:
            assert pump(stream) == {"processed": 1, "acknowledged": 1, "backlog": 0, "dead": 0}
            assert EventNotification.objects.get().event_id == row.event_id
            pending_id = stream.execute_command("XADD", key, "*", "event_id", str(row.event_id))
            stream.execute_command("XREADGROUP", "GROUP", "inbox", "prior", "COUNT", 1, "STREAMS", key, ">")
            stream.execute_command("XCLAIM", key, "inbox", "prior", 0, pending_id, "IDLE", 2000)
            assert pump(stream)["acknowledged"] == 1
            assert EventNotification.objects.count() == 1
            assert stream.execute_command("XLEN", key) == 0
        finally:
            stream.execute_command("EXPIRE", key, 60)
            stream.close()


def test_tls_stream_requires_certificate_and_hostname() -> None:
    with override_settings(NOVA_OUTBOX_REDIS_URL="rediss://stream.example.org/0"):
        with patch("trades.services.events.Redis.from_url") as factory:
            broker()
        assert factory.call_args.kwargs["ssl_check_hostname"] is True
        assert factory.call_args.kwargs["ssl_cert_reqs"] == "required"
