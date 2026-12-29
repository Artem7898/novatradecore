"""Exercise the ingest pool through ASGI frames, actual Django middleware and the test DB."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import IO, TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.asgi import get_asgi_application
from django.test import override_settings
from django.urls import include, path

from trades import telemetry
from trades.models import AccessRecord, OutboxEvent, RiskDecision, Trade

if TYPE_CHECKING:
    from django.core.handlers.asgi import ASGIRequest
    from django.http import HttpResponseBase

    from config.ingest import IngestApplication, Receive

pytestmark = pytest.mark.django_db(transaction=True)
INGEST = "/api/v1/trades/ingest/"
TRACE_ID = "1234567890abcdef1234567890abcdef"
PARENT = f"00-{TRACE_ID}-1234567890abcdef-01"
AUDIT = "trades.access_audit.ActionMiddleware"
Message = dict[str, Any]


@pytest.fixture
def app(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[IngestApplication]:
    from config.ingest import IngestApplication
    from trades.api.v1 import ingest_sync

    class WorkerRoutes:
        urlpatterns = [
            path(INGEST.lstrip("/"), ingest_sync, name="ingest_trade"),
            path("", include("config.urls")),
        ]

    monkeypatch.delenv("NOVA_ACCESS_POLICY", raising=False)
    monkeypatch.setattr(telemetry, "_REG", telemetry.Registry())
    mode = getattr(request, "param", None)
    journal = mode == "journal"
    middleware = [entry for entry in settings.MIDDLEWARE if entry != AUDIT]
    if journal:
        middleware.insert(middleware.index("trades.telemetry.TelemetryMiddleware") + 1, AUDIT)
    with override_settings(
        ROOT_URLCONF=WorkerRoutes, MIDDLEWARE=middleware, NOVA_OUTBOX_ENABLED=journal, NOVA_OUTBOX_CAPACITY=100
    ):
        worker = IngestApplication(get_asgi_application(), 1 if mode == "single" else 4)
        try:
            yield worker
        finally:
            worker.close()


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict[str, Any]:
        return json.loads(self.body)


async def _request(
    app: IngestApplication,
    data: dict[str, str] | bytes,
    headers: dict[str, str],
    *,
    method: str = "POST",
    url: str = INGEST,
    scheme: str = "https",
    correlation: str = "worker-1",
    disconnect: bool = False,
    receive: Receive | None = None,
) -> Reply:
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    fields = {
        "host": "testserver",
        "content-type": "application/json",
        "content-length": str(len(body)),
        "x-correlation-id": correlation,
        "traceparent": PARENT,
        **headers,
    }
    scope: Message = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "method": method,
        "http_version": "1.1",
        "path": url,
        "raw_path": url.encode(),
        "scheme": scheme,
        "query_string": b"",
        "root_path": "",
        "headers": [(key.lower().encode(), value.encode()) for key, value in fields.items()],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    }
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    outgoing: list[Mapping[str, Any]] = []
    cut = len(body) // 2
    if cut:
        incoming.put_nowait({"type": "http.request", "body": body[:cut], "more_body": True})
    if disconnect:
        incoming.put_nowait({"type": "http.disconnect"})
    else:
        incoming.put_nowait({"type": "http.request", "body": body[cut:], "more_body": False})

    async def send(message: Mapping[str, Any]) -> None:
        outgoing.append(message)

    await asyncio.wait_for(app(scope, receive or incoming.get, send), timeout=10)
    if disconnect:
        assert outgoing == []
        return Reply(0, {}, b"")
    start, *chunks = outgoing
    assert start["type"] == "http.response.start"
    assert chunks and all(chunk["type"] == "http.response.body" for chunk in chunks)
    assert all(chunk.get("more_body") for chunk in chunks[:-1]) and not chunks[-1].get("more_body")
    values = {key.decode().lower(): value.decode("latin-1") for key, value in start["headers"]}
    result = b"".join(chunk.get("body", b"") for chunk in chunks)
    if "content-length" in values:
        assert int(values["content-length"]) == len(result)
    return Reply(start["status"], values, result)


def _scope(monkeypatch: pytest.MonkeyPatch, permission: str) -> None:
    policy = {
        "tenants": {"desk": {"exchanges": ["binance"], "limit": 100}},
        "clients": {"test-client": {"tenant": "desk", "scopes": [permission]}},
    }
    monkeypatch.setenv("NOVA_ACCESS_POLICY", json.dumps(policy))


async def test_ingest_contract_and_trace(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    with patch.object(app.default, "handle", wraps=app.default.handle) as fallback:
        created = await _request(app, trade_payload, auth_headers)
        fallback.assert_not_awaited()
    assert created.status == 201
    assert created.headers["content-type"] == "application/json"
    assert created.headers["x-frame-options"] == "DENY"
    assert created.headers["x-content-type-options"] == "nosniff"
    assert created.headers["x-correlation-id"] == "worker-1"
    assert created.headers["traceparent"].split("-")[1] == TRACE_ID
    assert created.headers["traceparent"] != PARENT
    original = created.json()
    assert Decimal(original["notional"]) == Decimal("1577.625")
    assert original["risk"]["is_high_risk"] is False
    replay = await _request(app, trade_payload, auth_headers, correlation="worker-2")
    assert replay.status == 200 and replay.json()["id"] == original["id"]
    assert replay.headers["x-correlation-id"] == "worker-2"
    conflict = await _request(app, trade_payload | {"price": "90"}, auth_headers)
    assert conflict.status == 409 and conflict.json() == {"error": "Event key conflicts with an existing trade"}
    invalid = await _request(app, b'{"symbol":', auth_headers)
    assert invalid.status == 422 and invalid.json() == {"error": "Invalid trade payload"}
    saved = await Trade.objects.aget()
    assert str(saved.pk) == original["id"] and saved.price == Decimal("150.25")
    assert (await RiskDecision.objects.aget()).correlation_id == "worker-1"
    assert not await OutboxEvent.objects.aexists()
    stats = telemetry.snapshot()
    assert stats["requests"] == stats["ingest_requests"] == 4
    assert stats["duplicates"] == stats["conflicts"] == 1


async def test_authorization_and_quota(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("trades.api.security.time", lambda: 12345678)
    with override_settings(INGEST_RATE_LIMIT=1):
        denied = await _request(app, trade_payload, {})
        assert denied.status == 401 and denied.headers["www-authenticate"] == "Bearer"
        assert (await _request(app, trade_payload, auth_headers)).status == 201
        limited = await _request(app, trade_payload | {"trade_id": "second"}, auth_headers)
        assert limited.status == 429 and limited.json() == {"error": "Rate limit exceeded"}
        assert int(limited.headers["retry-after"]) > 0
    assert await Trade.objects.acount() == 1


@pytest.mark.parametrize("app", ["journal"], indirect=True)
async def test_policy_receipts_and_outbox(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, "trades:read")
    assert (await _request(app, trade_payload, auth_headers)).status == 403
    _scope(monkeypatch, "trades:write")
    assert (await _request(app, trade_payload, auth_headers, scheme="http")).status == 403
    other = trade_payload | {"exchange_id": "not-assigned"}
    assert (await _request(app, other, auth_headers)).status == 403
    assert not await Trade.objects.aexists() and not await OutboxEvent.objects.aexists()
    assert (await _request(app, trade_payload, auth_headers, correlation="accepted")).status == 201
    assert (await _request(app, trade_payload, auth_headers, correlation="repeat")).status == 200
    changed = trade_payload | {"quantity": "1"}
    assert (await _request(app, changed, auth_headers, correlation="conflict")).status == 409
    assert await AccessRecord.objects.filter(status=403).acount() == 3
    receipt = await AccessRecord.objects.aget(status=201)
    assert receipt.action == "v1.ingest" and receipt.correlation_id == "accepted"
    assert len(receipt.actor) == len(receipt.tenant) == 64
    assert (await AccessRecord.objects.aget(status=200)).actor == receipt.actor
    assert (await AccessRecord.objects.aget(status=409)).correlation_id == "conflict"
    assert await OutboxEvent.objects.acount() == 2
    for kind, correlation in (("trade.accepted", "accepted"), ("trade.conflict", "conflict")):
        event = await OutboxEvent.objects.aget(kind=kind)
        assert event.correlation_id == correlation and event.traceparent.split("-")[1] == TRACE_ID


@pytest.mark.parametrize("partial", [False, True])
async def test_early_disconnect_does_not_commit(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str], partial: bool
) -> None:
    await _request(app, trade_payload if partial else b"", auth_headers, disconnect=True)
    assert not await Trade.objects.aexists() and not await RiskDecision.objects.aexists()
    assert (await _request(app, trade_payload, auth_headers)).status == 201


async def test_default_handler_and_method(app: IngestApplication) -> None:
    with patch.object(app.default, "handle", wraps=app.default.handle) as fallback:
        live = await _request(app, b"", {}, method="GET", url="/health/live/")
        fallback.assert_awaited_once()
    assert live.status == 200 and live.json() == {"status": "ok"}
    wrong = await _request(app, b"", {}, method="GET")
    assert wrong.status == 405 and wrong.headers["allow"] == "POST"
    assert telemetry.snapshot()["ingest_requests"] == 0


async def test_concurrent_context_isolation(app: IngestApplication, auth_headers: dict[str, str]) -> None:
    replies = await asyncio.gather(
        *(_request(app, b"broken", auth_headers, correlation=f"request-{i}") for i in range(12))
    )
    for i, reply in enumerate(replies):
        assert reply.status == 422 and reply.headers["x-correlation-id"] == f"request-{i}"
    assert len({reply.headers["traceparent"] for reply in replies}) == len(replies)
    assert telemetry.snapshot()["ingest_requests"] == len(replies)


async def test_body_limit_before_write(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=8):
        response = await _request(app, trade_payload, auth_headers)
    assert response.status == 413 and response.json() == {"error": "Request body too large"}
    assert not await Trade.objects.aexists()


@pytest.mark.parametrize("app", ["journal"], indirect=True)
async def test_full_outbox_rolls_back_trade(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    with override_settings(NOVA_OUTBOX_CAPACITY=1):
        assert (await _request(app, trade_payload, auth_headers)).status == 201
        full = await _request(app, trade_payload | {"trade_id": "second"}, auth_headers)
    assert full.status == 503 and full.headers["retry-after"] == "1"
    assert full.json() == {"error": "Event queue unavailable"}
    assert await Trade.objects.acount() == 1
    assert await RiskDecision.objects.acount() == 1
    assert await OutboxEvent.objects.acount() == 1


@pytest.mark.parametrize("app", ["single"], indirect=True)
async def test_cancel_waiting_closes_body_without_stealing_slot(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    buffered = asyncio.Event()
    files: list[IO[bytes]] = []
    read_body = app.default.read_body

    async def observe(receive: Receive) -> IO[bytes]:
        body = await read_body(receive)
        files.append(body)
        buffered.set()
        return body

    await app.slots.acquire()
    try:
        with patch.object(app.default, "read_body", side_effect=observe):
            pending = asyncio.create_task(_request(app, trade_payload, auth_headers))
            await asyncio.wait_for(buffered.wait(), timeout=5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert files[0].closed and app.slots.locked()
        assert not await Trade.objects.aexists()
    finally:
        app.slots.release()
    assert (await _request(app, trade_payload, auth_headers)).status == 201


@pytest.mark.parametrize("app", ["single"], indirect=True)
async def test_cancel_running_defers_release_and_replay_is_safe(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    resume = threading.Event()
    files: list[IO[bytes]] = []
    create_request = app.default.create_request

    def paused(scope: Mapping[str, Any], body: IO[bytes]) -> tuple[ASGIRequest, None] | tuple[None, HttpResponseBase]:
        files.append(body)
        loop.call_soon_threadsafe(entered.set)
        if not resume.wait(timeout=5):
            raise TimeoutError("worker was never released")
        return create_request(scope, body)

    with patch.object(app.default, "create_request", side_effect=paused):
        pending = asyncio.create_task(_request(app, trade_payload, auth_headers, correlation="canceled-caller"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            # A disconnected client cannot release the slot or close the worker's input.
            assert app.slots.locked() and not files[0].closed
        finally:
            resume.set()
        await asyncio.wait_for(app.slots.acquire(), timeout=5)
        app.slots.release()
    assert files[0].closed
    retry = await _request(app, trade_payload, auth_headers, correlation="retry")
    assert retry.status == 200 and retry.headers["x-correlation-id"] == "retry"
    assert (await RiskDecision.objects.aget()).correlation_id == "canceled-caller"
    assert await Trade.objects.acount() == 1


@pytest.mark.parametrize("app", ["single"], indirect=True)
async def test_executor_failure_returns_slot_for_next_request(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    with patch.object(app.pool, "submit", side_effect=RuntimeError("executor closed")):
        with pytest.raises(RuntimeError, match="executor closed"):
            await _request(app, trade_payload, auth_headers)
    assert not app.slots.locked() and not await Trade.objects.aexists()
    assert (await _request(app, trade_payload, auth_headers)).status == 201


@pytest.mark.parametrize("app", ["single"], indirect=True)
async def test_pending_limit_rejects_excess_before_reading_body(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    app.max_pending = 1
    reading = asyncio.Event()
    disconnect = asyncio.Event()

    async def slow_upload() -> Message:
        reading.set()
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def forbidden_read() -> Message:
        raise AssertionError("overloaded requests must be rejected before receiving any bytes")

    first = asyncio.create_task(_request(app, trade_payload, auth_headers, disconnect=True, receive=slow_upload))
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        assert app.pending == 1
        rejected = await _request(app, trade_payload, auth_headers, receive=forbidden_read)
        assert rejected.status == 503 and rejected.headers["retry-after"] == "1"
        assert rejected.json() == {"error": "Ingest queue full"}
        assert "novatrade_ingest_queue_full_total 1" in telemetry.metrics_text()
        assert "novatrade_ingest_errors_total 1" in telemetry.metrics_text()
        assert telemetry.snapshot()["ingest_requests"] == 1
        assert app.pending == 1
    finally:
        disconnect.set()
        await first
    assert app.pending == 0 and not await Trade.objects.aexists()
    assert (await _request(app, trade_payload, auth_headers)).status == 201
    assert telemetry.snapshot()["ingest_requests"] == 2
    assert "novatrade_ingest_queue_full_total 1" in telemetry.metrics_text()
    assert app.pending == 0


@pytest.mark.parametrize("app", ["single"], indirect=True)
async def test_disconnect_after_upload_discards_body_and_releases_waiter(
    app: IngestApplication, trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    app.max_pending = 1
    frames: asyncio.Queue[Message] = asyncio.Queue()
    frames.put_nowait({"type": "http.request", "body": json.dumps(trade_payload).encode(), "more_body": False})
    waiting = asyncio.Event()
    files: list[IO[bytes]] = []
    read_body = app.default.read_body

    async def receive() -> Message:
        if frames.empty():
            waiting.set()
        return await frames.get()

    async def observe(reader: Receive) -> IO[bytes]:
        body = await read_body(reader)
        files.append(body)
        return body

    await app.slots.acquire()
    try:
        with patch.object(app.default, "read_body", side_effect=observe):
            pending = asyncio.create_task(_request(app, trade_payload, auth_headers, disconnect=True, receive=receive))
            try:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                assert app.pending == 1 and not files[0].closed
            finally:
                frames.put_nowait({"type": "http.disconnect"})
                await asyncio.wait_for(pending, timeout=5)
        assert files[0].closed and app.pending == 0 and app.slots.locked()
        assert not await Trade.objects.aexists() and not await RiskDecision.objects.aexists()
    finally:
        app.slots.release()
    assert (await _request(app, trade_payload, auth_headers)).status == 201
    assert app.pending == 0
