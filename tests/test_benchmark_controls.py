"""Deterministic benchmark checks without load generation or real sleeping."""

import json
from dataclasses import dataclass

import pytest

from scripts import benchmark_controls as bench


@dataclass
class Clock:
    ns: int = 5_000_000_000

    def read(self) -> int:
        return self.ns

    def sleep(self, seconds: float) -> None:
        self.ns += max(1, round(seconds * 1_000_000_000))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(bench, "perf_counter_ns", clock.read)
    monkeypatch.setattr(bench, "sleep", clock.sleep)
    return clock


def test_nearest_rank_includes_failed_checks(clock: Clock) -> None:
    delays = iter(range(1, 101))

    def work() -> None:
        number = next(delays)
        clock.ns += number * 1000
        if number == 99:
            raise ValueError("example")

    result = bench.measure(work, 100, 1)
    assert result["latency_ms"] == {"p50": 0.05, "p95": 0.095, "p99": 0.099}
    assert result["errors"] == 1 and result["successes"] == 99
    assert result["error_counts"] == {"ValueError": 1}
    assert result["samples"][98]["error"] == "ValueError"
    assert result["drain_ms"] == 0


def test_overload_keeps_all_original_deadlines(clock: Clock) -> None:
    def slow() -> None:
        clock.ns += 400_000_000

    result = bench.measure(slow, 3, 1)
    assert [s["scheduled_ns"] for s in result["samples"]] == [0, 333_333_333, 666_666_666]
    assert [s["latency_ns"] for s in result["samples"]] == [400_000_000, 466_666_667, 533_333_334]
    assert result["samples"][2]["start_lag_ns"] == 133_333_334
    assert result["drain_ms"] == 200


def test_cli_checks_actual_in_process_policy(clock: Clock, capsys: pytest.CaptureFixture[str]) -> None:
    assert bench.main(["--rates", "1", "2", "--seconds", "1"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["scope"] == "in_process_valid_price_and_pretrade" and "HTTP" in data["excludes"]
    assert data["snapshot"]["active_orders"] == 32 and data["snapshot"]["holdings"] == 16
    assert [run["successes"] for run in data["runs"]] == [1, 2]
    assert clock.ns == 5_500_000_000


def test_cli_default_windows_and_error_exit(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def error() -> None:
        raise RuntimeError("no payload in output")

    monkeypatch.setattr(bench, "_workload", lambda: error)
    assert bench.main([]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [(run["target_per_second"], run["seconds"], run["errors"]) for run in data["runs"]] == [
        (100, 10, 1000),
        (300, 10, 3000),
    ]
    assert all(s["error"] == "RuntimeError" for run in data["runs"] for s in run["samples"])
    assert clock.ns > 5_000_000_000


@pytest.mark.parametrize("args", [["--rates", "0"], ["--seconds", "-1"], ["--rates", "1001"], ["--seconds", "61"]])
def test_bad_arguments_rejected_before_measurement(args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        bench.main(args)
    assert exc.value.code == 2
