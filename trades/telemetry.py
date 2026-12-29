"""Bounded process-local Prometheus metrics and W3C trace context for Django and workers."""

import math
import re
from bisect import bisect_left
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from inspect import iscoroutinefunction
from itertools import accumulate
from threading import Lock
from time import perf_counter
from typing import cast
from uuid import uuid4

import structlog
from django.http import HttpRequest, HttpResponseBase
from django.utils.decorators import sync_and_async_middleware
from structlog.typing import EventDict, WrappedLogger

_CORRELATION: ContextVar[str | None] = ContextVar("nova_correlation", default=None)
_PARENT: ContextVar[str | None] = ContextVar("nova_traceparent", default=None)
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_TRACE = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_SPANS = {"http", "ingest", "publish", "consume", "rpc", "ledger", "reconcile", "worker", "risk", "outbox", "webhook"}
_EVENTS = {
    "trade_ingested",
    "trade_storage_unavailable",
    "ingest_rate_limit_unavailable",
    "span_finished",
    "http_response",
}
_LOG = structlog.get_logger(__name__)


def correlation_id() -> str:
    """Return the current operation ID, or an independent ID outside a span."""
    return _CORRELATION.get() or uuid4().hex


def traceparent() -> str:
    """Header for a downstream call made from the current scope."""
    return _PARENT.get() or f"00-{uuid4().hex}-{uuid4().hex[:16]}-01"


def redact(_: WrappedLogger, _method: str, event: EventDict) -> EventDict:
    """Allow only service-generated metadata, never arbitrary request fields or exception text."""
    name = event.get("event")
    safe: EventDict = {"event": name if isinstance(name, str) and name in _EVENTS else "application_event"}
    if type(event.get("created")) is bool:
        safe["created"] = event["created"]
    kind = event.get("error_type")
    if isinstance(kind, str) and re.fullmatch(r"[A-Za-z]{1,48}(?:Error|Exception)", kind):
        safe["error_type"] = kind
    if type(event.get("status")) is int and 100 <= event["status"] <= 599:
        safe["status"] = event["status"]
    if name == "span_finished":
        if isinstance(event.get("span"), str) and event["span"] in _SPANS:
            safe["span"] = event["span"]
        if type(event.get("ok")) is bool:
            safe["ok"] = event["ok"]
        elapsed = event.get("duration_ms")
        if isinstance(elapsed, float) and math.isfinite(elapsed):
            safe["duration_ms"] = elapsed
        parent = event.get("parent_span_id")
        if isinstance(parent, str) and re.fullmatch("[0-9a-f]{16}", parent):
            safe["parent_span_id"] = parent
    active = _PARENT.get()
    if active is not None:
        _, trace_id, span_id, _flags = active.split("-")
        safe.update(correlation_id=correlation_id(), trace_id=trace_id, span_id=span_id)
    return safe


@contextmanager
def span(name: str, *, correlation: str | None = None, traceparent: str | None = None) -> Generator[None, None, None]:
    """Propagate only version 00 traceparent. Do not forward arbitrary baggage or tracestate."""
    incoming = _CORRELATION.get() if correlation is None else correlation
    cid = incoming if incoming and _ID.fullmatch(incoming) else uuid4().hex
    parent = _TRACE.fullmatch((traceparent if traceparent is not None else _PARENT.get()) or "")
    if parent and int(parent[1], 16) and int(parent[2], 16):
        trace, parent_id, flags = parent.groups()
    else:
        trace, parent_id, flags = uuid4().hex, None, "01"
    current = f"00-{trace}-{uuid4().hex[:16]}-{flags}"
    cid_token = _CORRELATION.set(cid)
    trace_token = _PARENT.set(current)
    start = perf_counter()
    ok = False
    try:
        yield
        ok = True
    finally:
        try:
            if structlog.is_configured():
                _LOG.info(
                    "span_finished",
                    span=name if name in _SPANS else "worker",
                    ok=ok,
                    parent_span_id=parent_id,
                    duration_ms=round((perf_counter() - start) * 1000, 3),
                )
        finally:
            _PARENT.reset(trace_token)
            _CORRELATION.reset(cid_token)


_BOUNDS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)


class _Histogram:
    def __init__(self) -> None:
        self.bins = [0] * (len(_BOUNDS) + 1)
        self.total = 0.0
        self.count = 0

    def add(self, seconds: float) -> None:
        self.bins[bisect_left(_BOUNDS, seconds)] += 1
        self.total += seconds
        self.count += 1

    def lines(self, key: str) -> Iterator[str]:
        yield f"# TYPE {key} histogram"
        for bound, n in zip((*_BOUNDS, "+Inf"), accumulate(self.bins), strict=True):
            yield f'{key}_bucket{{le="{bound}"}} {n}'
        yield f"{key}_sum {self.total}"
        yield f"{key}_count {self.count}"


class Registry:
    def __init__(self) -> None:
        self.lock = Lock()
        self.http = _Histogram()
        self.rpc = _Histogram()
        self.success = _Histogram()
        self.recent: deque[float] = deque(maxlen=1024)
        self.statuses = [0] * 5
        self.counters = dict.fromkeys(
            (
                "ingest_requests",
                "ingest_errors",
                "ingest_queue_full",
                "ingest_duplicates",
                "ingest_conflicts",
                "rpc_errors",
                "balance_differences",
                "risk_comparisons",
                "risk_v1_only",
                "risk_v2_only",
                "risk_v2_reviews",
            ),
            0,
        )
        self.lag: float | None = None
        self.depth: int | None = None

    def record(self, seconds: float, status: int, ingest: bool) -> None:
        with self.lock:
            self.http.add(seconds)
            self.recent.append(seconds)
            self.statuses[status // 100 - 1 if 100 <= status < 600 else 4] += 1
            if ingest:
                self.counters["ingest_requests"] += 1
                self.counters["ingest_errors"] += int(status >= 500)
                self.counters["ingest_duplicates"] += int(status == 200)
                self.counters["ingest_conflicts"] += int(status == 409)
                if 200 <= status < 300:
                    self.success.add(seconds)


_REG = Registry()


def observe_rpc(seconds: float, ok: bool) -> None:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("invalid_rpc_duration")
    with _REG.lock:
        _REG.rpc.add(seconds)
        _REG.counters["rpc_errors"] += int(not ok)


def observe_ingest_overload(seconds: float) -> None:
    """Queue admission runs outside Django's HTTP middleware."""
    _REG.record(seconds, 503, True)
    with _REG.lock:
        _REG.counters["ingest_queue_full"] += 1


def observe_risk(v1_high: bool, v2_breach: bool, v2_review: bool) -> None:
    """Compare committed, enrolled fills. Reviews are separate from post-fill breaches."""
    with _REG.lock:
        _REG.counters["risk_comparisons"] += 1
        _REG.counters["risk_v1_only"] += int(v1_high and not v2_breach)
        _REG.counters["risk_v2_only"] += int(v2_breach and not v1_high)
        _REG.counters["risk_v2_reviews"] += int(v2_review)


def balance_mismatch() -> None:
    with _REG.lock:
        _REG.counters["balance_differences"] += 1


def set_lag(seconds: float) -> None:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("invalid_lag")
    with _REG.lock:
        _REG.lag = seconds


def queue_depth(count: int) -> None:
    if type(count) is not int or count < 0:
        raise ValueError("invalid_queue_depth")
    with _REG.lock:
        _REG.depth = count


def snapshot() -> dict[str, int | float]:
    """Admin metrics since this process started. p95 uses the latest 1024 HTTP requests."""
    with _REG.lock:
        recent = sorted(_REG.recent)
        return {
            "requests": _REG.http.count,
            "errors": _REG.statuses[4],
            "ingest_requests": _REG.counters["ingest_requests"],
            "duplicates": _REG.counters["ingest_duplicates"],
            "conflicts": _REG.counters["ingest_conflicts"],
            "p95_ms": round(recent[math.ceil(0.95 * len(recent)) - 1] * 1000, 3) if recent else 0,
            "rpc_count": _REG.rpc.count,
            "rpc_errors": _REG.counters["rpc_errors"],
            "balance_differences": _REG.counters["balance_differences"],
            "lag_seconds": _REG.lag or 0,
            "lag_observed": int(_REG.lag is not None),
            "queue_depth": _REG.depth or 0,
            "queue_depth_observed": int(_REG.depth is not None),
        }


def metrics_text() -> str:
    """Prometheus text exposition 0.0.4 with fixed, low-cardinality dimensions."""
    with _REG.lock:
        lines: list[str] = []
        for name, count in {
            **_REG.counters,
            "http_requests": _REG.http.count,
            "http_errors": _REG.statuses[4],
            "ingest_successes": _REG.success.count,
        }.items():
            metric = f"novatrade_{name}_total"
            lines.extend((f"# TYPE {metric} counter", f"{metric} {count}"))
        lines.append("# TYPE novatrade_http_responses_total counter")
        for index, count in enumerate(_REG.statuses, 1):
            lines.append(f'novatrade_http_responses_total{{status_class="{index}xx"}} {count}')
        for name, number in (("reconciliation_lag_seconds", _REG.lag), ("queue_depth", _REG.depth)):
            observed = name.removesuffix("_seconds") + "_observed"
            lines.extend(
                (
                    f"# TYPE novatrade_{name} gauge",
                    f"novatrade_{name} {number or 0}",
                    f"# TYPE novatrade_{observed} gauge",
                    f"novatrade_{observed} {int(number is not None)}",
                )
            )
        for name, histogram in (("http", _REG.http), ("rpc", _REG.rpc), ("ingest_success", _REG.success)):
            lines.extend(histogram.lines(f"novatrade_{name}_duration_seconds"))
    output: list[str] = []
    for line in lines:
        if line.startswith("# TYPE "):
            metric = line.split()[2]
            title = metric.removeprefix("novatrade_").replace("_", " ")
            output.append(f"# HELP {metric} Process-local {title}.")
        output.append(line)
    return "\n".join(output) + "\n"


_Sync = Callable[[HttpRequest], HttpResponseBase]
_Async = Callable[[HttpRequest], Awaitable[HttpResponseBase]]


@contextmanager
def _request(request: HttpRequest) -> Generator[Callable[[HttpResponseBase], HttpResponseBase], None, None]:
    started = perf_counter()
    status = 500

    def finish(response: HttpResponseBase) -> HttpResponseBase:
        nonlocal status
        status = response.status_code
        response["X-Correlation-ID"] = correlation_id()
        response["traceparent"] = traceparent()
        return response

    with span(
        "http", correlation=request.headers.get("X-Correlation-ID"), traceparent=request.headers.get("traceparent")
    ):
        try:
            yield finish
        finally:
            if request.path_info not in ("/metrics", "/metrics/"):
                ingest = request.method == "POST" and request.path_info == "/api/v1/trades/ingest/"
                _REG.record(perf_counter() - started, status, ingest)
            _LOG.info("http_response", status=status)


@sync_and_async_middleware
def TelemetryMiddleware(get_response: _Sync | _Async) -> _Sync | _Async:
    """Keep Django's native sync or async execution mode. Context survives sync_to_async."""
    if iscoroutinefunction(get_response):
        async_handler = cast(_Async, get_response)

        async def dispatch_async(request: HttpRequest) -> HttpResponseBase:
            with _request(request) as finish:
                return finish(await async_handler(request))

        return dispatch_async
    handler = cast(_Sync, get_response)

    def dispatch(request: HttpRequest) -> HttpResponseBase:
        with _request(request) as finish:
            return finish(handler(request))

    return dispatch
