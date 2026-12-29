"""Metrics, context isolation between ASGI tasks, propagation and safe JSON fields."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pytest
from asgiref.sync import sync_to_async
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.test import RequestFactory

from trades import telemetry as t

_PARENT = "00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
_INGEST = "/api/v1/trades/ingest/"
_Sync = Callable[[HttpRequest], HttpResponseBase]
_Async = Callable[[HttpRequest], Awaitable[HttpResponseBase]]


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t, "_REG", t.Registry())


def test_http_accounting_and_histograms() -> None:
    request = RequestFactory().post(_INGEST)
    for status in (201, 200, 409, 422, 503):
        handler = cast(_Sync, t.TelemetryMiddleware(lambda _, code=status: HttpResponse(status=code)))
        assert handler(request).status_code == status
    live = cast(_Sync, t.TelemetryMiddleware(lambda _: HttpResponse()))
    live(RequestFactory().get("/metrics/"))
    live(RequestFactory().get("/health/live/"))
    view = t.snapshot()
    assert view["requests"] == 6 and view["errors"] == 1 and view["ingest_requests"] == 5
    assert view["duplicates"] == view["conflicts"] == 1
    lines = t.metrics_text().splitlines()
    assert 'novatrade_http_responses_total{status_class="4xx"} 2' in lines
    assert 'novatrade_http_duration_seconds_bucket{le="+Inf"} 6' in lines
    assert "novatrade_ingest_success_duration_seconds_count 2" in lines
    assert "novatrade_ingest_successes_total 2" in lines
    assert "novatrade_ingest_errors_total 1" in lines
    assert "novatrade_ingest_duplicates_total 1" in lines
    assert "novatrade_ingest_conflicts_total 1" in lines
    assert len(lines) == len(set(lines))


def test_bounded_recent_percentile(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = t.Registry()
    monkeypatch.setattr(t, "_REG", reg)
    assert t.snapshot()["p95_ms"] == 0
    for i in range(1, 21):
        reg.record(i / 1000, 200, False)
    assert t.snapshot()["p95_ms"] == 19
    for _ in range(1024):
        reg.record(0.001, 200, False)
    assert t.snapshot()["p95_ms"] == 1 and t.snapshot()["requests"] == 1044


def test_rpc_errors_and_gauges() -> None:
    assert t.snapshot()["queue_depth_observed"] == t.snapshot()["lag_observed"] == 0
    t.observe_rpc(0.005, True)
    t.observe_rpc(60, False)
    t.queue_depth(0)
    t.balance_mismatch()
    t.set_lag(1.25)
    values = t.snapshot()
    assert values["rpc_count"] == 2 and values["rpc_errors"] == 1
    assert values["lag_seconds"] == 1.25 and values["balance_differences"] == 1
    assert values["queue_depth_observed"] == values["lag_observed"] == 1
    lines = t.metrics_text().splitlines()
    assert 'novatrade_rpc_duration_seconds_bucket{le="0.005"} 1' in lines
    assert 'novatrade_rpc_duration_seconds_bucket{le="30"} 1' in lines
    assert 'novatrade_rpc_duration_seconds_bucket{le="+Inf"} 2' in lines
    assert "novatrade_rpc_duration_seconds_count 2" in lines
    assert "novatrade_reconciliation_lag_seconds 1.25" in lines
    assert "novatrade_queue_depth_observed 1" in lines
    with pytest.raises(ValueError):
        t.observe_rpc(float("nan"), True)
    with pytest.raises(ValueError):
        t.queue_depth(-1)
    with pytest.raises(ValueError):
        t.set_lag(float("inf"))


def test_concurrent_updates_are_not_lost() -> None:
    def work(_: int) -> None:
        for _ in range(100):
            t.balance_mismatch()
            t.observe_rpc(0.1, False)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, range(10)))
    values = t.snapshot()
    assert values["rpc_count"] == values["rpc_errors"] == values["balance_differences"] == 1000


async def test_asgi_concurrency_orm_and_child_span() -> None:
    async def downstream(_: HttpRequest) -> HttpResponse:
        original = t.traceparent()
        await asyncio.sleep(0)
        with t.span("ingest"):
            assert t.traceparent().split("-")[1] == original.split("-")[1]
            assert t.traceparent() != original
            identifier = await sync_to_async(t.correlation_id, thread_sensitive=True)()
        assert t.traceparent() == original
        return HttpResponse(identifier)

    handler = cast(_Async, t.TelemetryMiddleware(downstream))
    requests = [
        RequestFactory().post(_INGEST, headers={"X-Correlation-ID": f"op_{i}", "traceparent": _PARENT})
        for i in range(8)
    ]
    replies = await asyncio.gather(*(handler(request) for request in requests))
    assert len({r["traceparent"] for r in replies}) == len(requests)
    for i, reply in enumerate(replies):
        assert reply["X-Correlation-ID"] == f"op_{i}" == cast(HttpResponse, reply).content.decode()
        assert reply["traceparent"].split("-")[1] == _PARENT.split("-")[1]
    assert t.snapshot()["requests"] == 8


@pytest.mark.parametrize("invalid", ["abc\n", "too long", "x" * 65, "name@example.com", ""])
def test_invalid_headers_are_replaced(invalid: str) -> None:
    handler = cast(_Sync, t.TelemetryMiddleware(lambda _: HttpResponse()))
    headers = {"X-Correlation-ID": invalid, "traceparent": "00-" + "0" * 32 + "-123456789abcdef0-01"}
    response = handler(RequestFactory().get("/health/live/", headers=headers))
    assert re.fullmatch("[0-9a-f]{32}", response["X-Correlation-ID"])
    assert int(response["traceparent"].split("-")[1], 16) != 0


def test_context_is_restored_after_exception() -> None:
    def fail(_: HttpRequest) -> HttpResponse:
        raise RuntimeError("test failure")

    handler = cast(_Sync, t.TelemetryMiddleware(fail))
    with t.span("worker", correlation="job-1", traceparent=_PARENT):
        before = t.traceparent()
        with pytest.raises(RuntimeError):
            handler(RequestFactory().get("/", headers={"X-Correlation-ID": "nested-id"}))
        assert t.traceparent() == before and t.correlation_id() == "job-1"
    assert t.snapshot()["errors"] == 1


def test_redaction_uses_context_and_discards_untrusted_values() -> None:
    with t.span("publish", correlation="example-1", traceparent=_PARENT):
        clean = t.redact(
            None,
            "info",
            {
                "event": "trade_ingested",
                "created": True,
                "authorization": "private",
                "exchange": "private",
                "path": "/private",
                "body": {"unexpected": "private"},
                "correlation_id": "private",
                "trace_id": "private",
                "exc_info": "private",
            },
        )
        assert clean["event"] == "trade_ingested" and clean["created"] is True
        assert clean["correlation_id"] == "example-1" and clean["trace_id"] == _PARENT.split("-")[1]
        assert "private" not in json.dumps(clean)
    assert t.redact(None, "info", {"event": "untrusted@example.com"}) == {"event": "application_event"}


def test_async_boundary_can_reconstruct_parent() -> None:
    with t.span("publish", correlation="batch-31", traceparent=_PARENT):
        sent = {"correlation": t.correlation_id(), "traceparent": t.traceparent()}
    with t.span("consume", **sent):
        assert t.correlation_id() == "batch-31"
        assert t.traceparent().split("-")[1] == sent["traceparent"].split("-")[1]
        assert t.traceparent().split("-")[2] != sent["traceparent"].split("-")[2]
        with t.span("worker"):
            assert t.correlation_id() == "batch-31"
    assert t.correlation_id() != "batch-31"


async def test_django_middleware_runs_in_an_asgi_chain() -> None:
    from django.conf import settings
    from django.test import AsyncClient, override_settings

    name = "trades.telemetry.TelemetryMiddleware"
    chain = [name, *(str(m) for m in settings.MIDDLEWARE if m != name)]
    with override_settings(MIDDLEWARE=chain):
        result = await AsyncClient().get(
            "/health/live/", headers={"X-Correlation-ID": "probe-7", "traceparent": _PARENT}
        )
    assert result.status_code == 200
    assert result["X-Correlation-ID"] == "probe-7"
    assert result["traceparent"].split("-")[1] == _PARENT.split("-")[1]


async def test_scrape_requires_a_dedicated_credential_and_does_not_count_itself() -> None:
    from uuid import uuid4

    from django.test import AsyncClient, override_settings

    client = AsyncClient()
    with override_settings(NOVA_METRICS_TOKEN=""):
        assert (await client.get("/metrics/")).status_code == 404
    credential = uuid4().hex
    with override_settings(NOVA_METRICS_TOKEN=credential):
        assert (await client.get("/metrics/")).status_code == 401
        response = await client.get("/metrics/", headers={"Authorization": f"Bearer {credential}"})
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert response["Content-Type"].startswith("text/plain; version=0.0.4")
    assert "novatrade_http_requests_total 0\n" in response.content.decode()
    assert credential not in response.content.decode()
    assert t.snapshot()["requests"] == 0


def test_risk_divergence_has_fixed_dimensions():
    for high in (True, False):
        for breach in (True, False):
            t.observe_risk(high, breach, high and not breach)
    lines = t.metrics_text().splitlines()
    assert "novatrade_risk_comparisons_total 4" in lines
    assert "novatrade_risk_v1_only_total 1" in lines
    assert "novatrade_risk_v2_only_total 1" in lines
    assert "novatrade_risk_v2_reviews_total 1" in lines
