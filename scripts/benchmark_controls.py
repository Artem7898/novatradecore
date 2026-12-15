"""Open-loop, single-process valid_price + pretrade benchmark. No HTTP, database, network or order submission."""

import argparse
import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from platform import machine, python_implementation, python_version, system
from time import perf_counter_ns, sleep
from typing import TypedDict

from trades.controls.limits import Funds, Holding, Level, Order, Rule, Scope, Side, pretrade
from trades.controls.market import Instrument, MarketData, Quote, valid_price

_SECOND = 1_000_000_000
_ACTIVE = 32
_HOLDINGS = 16
_RECENT = 64


class Sample(TypedDict):
    scheduled_ns: int
    start_lag_ns: int
    latency_ns: int
    error: str | None


class Run(TypedDict):
    target_per_second: int
    seconds: int
    scheduled: int
    successes: int
    errors: int
    error_counts: dict[str, int]
    drain_ms: float
    latency_ms: dict[str, float]
    samples: list[Sample]


def _workload() -> Callable[[], None]:
    """Re-evaluate the same USD snapshot for each scheduled arrival."""
    at = datetime(2026, 7, 6, 14, tzinfo=UTC)
    instrument = Instrument("paper", "SOL/USD", "SOLUSD", Decimal("0.05"), Decimal("0.01"), taker_fee_bps=Decimal(5))
    market = MarketData(
        instrument.venue,
        instrument.symbol,
        mark=Quote(Decimal(150), at - timedelta(seconds=1)),
        index=Quote(Decimal("150.05"), at),
        last=Quote(Decimal("150.20"), at),
    )
    symbols = (instrument.symbol, "DEMO1/USD", "DEMO2/USD", "DEMO3/USD")
    scopes = tuple(
        Scope("firm", f"desk{n // 8}", f"strategy{n // 4}", f"trader{n // 4}", symbols[n % 4]) for n in range(_HOLDINGS)
    )
    holdings = tuple(
        Holding(scope, f"owner{n // 4}", Decimal(n + 1 if n % 2 == 0 else -n), Decimal(150))
        for n, scope in enumerate(scopes)
    )
    sides: tuple[tuple[Side, Decimal], ...] = (("BUY", Decimal(149)), ("SELL", Decimal(151)))
    active = tuple(
        Order(scope, f"owner{n // 4}", side, Decimal(n + 1), price, fee_bps=instrument.taker_fee_bps)
        for n, scope in enumerate(scopes)
        for side, price in sides
    )
    recent = scopes * (_RECENT // len(scopes))
    candidate = Order(scopes[0], "owner0", "BUY", Decimal(2), Decimal("150.25"), fee_bps=instrument.taker_fee_bps)
    levels: tuple[Level, ...] = ("firm", "desk", "strategy", "trader", "instrument")
    rules = tuple(
        Rule(level, getattr(candidate.scope, level), Decimal(100), Decimal(50000), Decimal(1000000), 1000, 100)
        for level in levels
    )
    funds = Funds(Decimal(1000000), Decimal(1000000), Decimal(100), 2500)
    if (len(active), len(holdings), len(recent)) != (_ACTIVE, _HOLDINGS, _RECENT):
        raise ValueError("unexpected_snapshot_size")

    def evaluate() -> None:
        ref = valid_price(instrument, candidate.price, market, at)
        result = pretrade(
            candidate, mark=ref.price, funds=funds, rules=rules, active=active, holdings=holdings, recent=recent
        )
        if not result.allowed or len(result.exposures) != 5 or result.notional != Decimal("300.50"):
            raise ValueError("unexpected_decision")

    return evaluate


def _latency_ms(samples: list[Sample]) -> dict[str, float]:
    # Nearest rank over every completion, including failed checks.
    values = sorted(sample["latency_ns"] for sample in samples)
    return {f"p{q}": values[(len(values) * q + 99) // 100 - 1] / 1_000_000 for q in (50, 95, 99)}


def measure(work: Callable[[], None], rate: int, seconds: int) -> Run:
    if not 1 <= rate <= 1000 or not 1 <= seconds <= 60:
        raise ValueError("invalid_window")
    samples: list[Sample] = []
    errors: Counter[str] = Counter()
    start = perf_counter_ns()
    end = start
    for i in range(rate * seconds):
        # Absolute planned arrival. A slow iteration leaves backlog, never a new time origin.
        offset = i * _SECOND // rate
        due = start + offset
        actual = perf_counter_ns()
        while actual < due:
            sleep((due - actual) / _SECOND)
            actual = perf_counter_ns()
        error = None
        try:
            work()
        except Exception as exc:
            error = type(exc).__name__
            errors[error] += 1
        end = perf_counter_ns()
        samples.append(Sample(scheduled_ns=offset, start_lag_ns=actual - due, latency_ns=end - due, error=error))
    return Run(
        target_per_second=rate,
        seconds=seconds,
        scheduled=len(samples),
        successes=len(samples) - errors.total(),
        errors=errors.total(),
        error_counts=dict(errors),
        drain_ms=max(0, end - start - seconds * _SECOND) / 1_000_000,
        latency_ms=_latency_ms(samples),
        samples=samples,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rates", nargs="+", type=int, default=[100, 300], help="One to four scheduled rates, checks/s"
    )
    parser.add_argument("--seconds", type=int, default=10, help="Duration of each arrival window (1–60 seconds)")
    args = parser.parse_args(argv)
    rates: list[int] = args.rates
    if len(rates) > 4 or any(not 1 <= r <= 1000 for r in rates) or not 1 <= args.seconds <= 60:
        parser.error("Use up to four rates of 1–1000/s and a 1–60 second window")
    work = _workload()
    runs = [measure(work, rate, args.seconds) for rate in rates]
    report = {
        "scope": "in_process_valid_price_and_pretrade",
        "excludes": ["HTTP", "database", "network", "order_execution"],
        "scheduler": "open_loop_single_worker",
        "latency": "nearest rank, planned arrival to completion, all attempts",
        "snapshot": {
            "active_orders": _ACTIVE,
            "holdings": _HOLDINGS,
            "recent_orders": _RECENT,
            "limit_levels": 5,
            "currency": "USD",
        },
        "runtime": {
            "python": python_version(),
            "implementation": python_implementation(),
            "system": system(),
            "machine": machine(),
        },
        "runs": runs,
    }
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return int(any(run["errors"] for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
