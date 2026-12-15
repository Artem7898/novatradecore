"""Committed events are retried until a durable notification exists or the retry budget is spent."""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any, Protocol, cast

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError
from redis.retry import Retry

from trades.models import EventNotification, OutboxEvent, Trade
from trades.schemas.requests import TradeSchemaIn
from trades.telemetry import correlation_id, queue_depth, span, traceparent


class Stream(Protocol):
    def execute_command(self, *args: object) -> Any: ...
    def close(self) -> None: ...


class StreamFactory(Protocol):
    def from_url(self, url: str, **options: object) -> Stream: ...


class OutboxFull(DatabaseError):
    """The durable backlog has reached the configured limit."""


def depth() -> int:
    size = OutboxEvent.objects.filter(state__in=["pending", "sent", "dead"]).count()
    queue_depth(size)
    return size


def enqueue(trade: Trade, conflict: TradeSchemaIn | None = None) -> None:
    """Called only inside the claim transaction or a new transaction after conflict rollback."""
    if not settings.NOVA_OUTBOX_ENABLED:
        return
    if not connection.in_atomic_block:
        raise RuntimeError("outbox_requires_transaction")
    kind = "risk.high" if trade.is_high_risk else "trade.accepted"
    key = f"trade:{trade.id}"
    if conflict is not None:
        kind = "trade.conflict"
        # Financial values have at most nine decimals. Equivalent spellings yield the same alert.
        key += f":conflict:{conflict.symbol}:{conflict.side}:{conflict.price:.9f}:{conflict.quantity:.9f}"
    event_id = uuid.uuid5(uuid.NAMESPACE_URL, key)
    if connection.vendor == "postgresql":
        # Serialize the capacity check across writers. No external calls while holding this lock.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(174337821, 1)")
    if conflict is not None and OutboxEvent.objects.filter(pk=event_id).exists():
        return
    backlog = depth()
    if backlog >= settings.NOVA_OUTBOX_CAPACITY:
        raise OutboxFull
    OutboxEvent.objects.create(
        event_id=event_id,
        kind=kind,
        payload={
            "trade_id": str(trade.id),
            "risk_score": format(trade.risk_score, "f"),
            "is_high_risk": trade.is_high_risk,
        },
        correlation_id=correlation_id(),
        traceparent=traceparent(),
    )
    transaction.on_commit(lambda: queue_depth(backlog + 1), robust=True)


@transaction.atomic
def record_conflict(trade: Trade, data: TradeSchemaIn) -> None:
    enqueue(trade, data)


def broker() -> Stream:
    url = settings.NOVA_OUTBOX_REDIS_URL
    if not isinstance(url, str) or not url.startswith(("redis://", "rediss://")):
        raise ValueError("invalid_event_broker")
    tls: dict[str, object] = {}
    if url.startswith("rediss://"):
        tls = {"ssl_cert_reqs": "required", "ssl_check_hostname": True}
    return cast(StreamFactory, Redis).from_url(
        url,
        decode_responses=True,
        protocol=2,
        socket_connect_timeout=2,
        socket_timeout=2,
        retry=Retry(NoBackoff(), 0),
        **tls,
    )


def stream_key() -> str:
    value = settings.NOVA_OUTBOX_NAMESPACE
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("invalid_outbox_namespace")
    return f"{value}:notifications:v1"


def _fail(row: OutboxEvent, code: str) -> None:
    row.last_error = code
    row.state = "dead" if row.attempts >= settings.NOVA_OUTBOX_MAX_ATTEMPTS else "pending"
    row.next_attempt_at = timezone.now() + timedelta(seconds=min(300, 2 ** (row.attempts - 1)))
    row.save(update_fields=["state", "last_error", "next_attempt_at", "attempts"])


@transaction.atomic
def publish_one(stream: Stream) -> bool:
    """A dropped broker message is retried from Postgres after the acknowledgement deadline."""
    row = (
        OutboxEvent.objects.select_for_update(skip_locked=True)
        .filter(state__in=["pending", "sent"], next_attempt_at__lte=timezone.now())
        .order_by("next_attempt_at", "event_id")
        .first()
    )
    if row is None:
        return False
    if row.attempts >= settings.NOVA_OUTBOX_MAX_ATTEMPTS:
        _fail(row, "ack_timeout")
        return True
    row.attempts += 1
    try:
        with span("publish", correlation=row.correlation_id, traceparent=row.traceparent):
            stream.execute_command(
                "XADD",
                stream_key(),
                "*",
                "event_id",
                str(row.event_id),
                "correlation_id",
                row.correlation_id,
                "traceparent",
                traceparent(),
            )
    except (RedisError, OSError):
        _fail(row, "publish_failed")
    else:
        row.state = "sent"
        row.last_error = ""
        row.next_attempt_at = timezone.now() + timedelta(seconds=settings.NOVA_OUTBOX_ACK_SECONDS)
        row.save(update_fields=["state", "last_error", "next_attempt_at", "attempts"])
    return True


@transaction.atomic
def consume(event_id: uuid.UUID) -> None:
    """Trust the durable snapshot only. A duplicate or stale pointer is harmless."""
    row = OutboxEvent.objects.select_for_update().filter(pk=event_id, state="sent").first()
    if row is None:
        return
    try:
        with transaction.atomic(), span("consume", correlation=row.correlation_id, traceparent=row.traceparent):
            EventNotification.objects.get_or_create(
                event_id=event_id,
                defaults={
                    "kind": row.kind,
                    "payload": row.payload,
                    "correlation_id": row.correlation_id,
                    "traceparent": traceparent(),
                },
            )
    except (DatabaseError, ValueError):
        _fail(row, "consumer_failed")
    else:
        row.state = "done"
        row.save(update_fields=["state"])


@transaction.atomic
def replay(event_id: uuid.UUID) -> bool:
    """Operator-triggered redrive of a dead letter, retaining its idempotency key."""
    return bool(
        OutboxEvent.objects.filter(pk=event_id, state="dead").update(
            state="pending", attempts=0, last_error="", next_attempt_at=timezone.now()
        )
    )


def pump(stream: Stream, limit: int = 50) -> dict[str, int]:
    if not settings.NOVA_OUTBOX_ENABLED or not 1 <= limit <= 500:
        raise ValueError("event_worker_disabled_or_invalid_limit")
    key, group = stream_key(), "inbox"
    worker = "dispatcher"
    with span("worker"):
        count = 0
        for _ in range(limit):
            if not publish_one(stream):
                break
            count += 1
        try:
            stream.execute_command("XGROUP", "CREATE", key, group, "0", "MKSTREAM")
        except ResponseError as exc:
            if not str(exc).startswith("BUSYGROUP"):
                raise
        claimed = stream.execute_command(
            "XAUTOCLAIM", key, group, worker, settings.NOVA_OUTBOX_ACK_SECONDS * 1000, "0-0", "COUNT", limit
        )
        entries: list[tuple[str, dict[str, str]]] = list(claimed[1])
        if len(entries) < limit:
            fresh = stream.execute_command(
                "XREADGROUP", "GROUP", group, worker, "COUNT", limit - len(entries), "STREAMS", key, ">"
            )
            if fresh:
                entries.extend(fresh[0][1])
        for message_id, fields in entries:
            try:
                event_id = uuid.UUID(fields.get("event_id", ""))
            except ValueError:
                pass  # Malformed stream pointer. The durable row remains eligible for redelivery.
            else:
                consume(event_id)
            # Commit before acknowledging. Redelivery after a crash observes the durable 'done' state.
            stream.execute_command("XACK", key, group, message_id)
            stream.execute_command("XDEL", key, message_id)
        return {
            "processed": count,
            "acknowledged": len(entries),
            "backlog": depth(),
            "dead": OutboxEvent.objects.filter(state="dead").count(),
        }
