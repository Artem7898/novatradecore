"""Persistent configuration history, cohort stability and emergency stop precedence."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import cast

import pytest

from trades.controls.rollout import Color, Decision, RolloutStore, bucket


def test_canary_assignment_survives_restart_and_increases_monotonically(tmp_path: Path) -> None:
    path = tmp_path / "rollout.sqlite"
    flags = RolloutStore(path)
    assert flags.decide("trend", "account-42") == Decision(False, "unconfigured", None, 0)
    # Pin byte encoding, separator, SHA-256 truncation and the strict boundary.
    assert bucket("trend", "account-42") == 2062
    assert flags.configure("trend", enabled=True, canary_bps=2062, actor="ops", reason="pilot") == 1
    assert RolloutStore(path).decide("trend", "account-42") == Decision(True, "active", "blue", 1)
    accounts = [f"acct-{n}" for n in range(50)]
    old = {s for s in accounts if flags.decide("trend", s).color == "green"}
    flags.configure("trend", enabled=True, canary_bps=5000, actor="ops", reason="expand", expected_revision=1)
    new = {s for s in accounts if flags.decide("trend", s).color == "green"}
    assert old and old < new
    assert flags.decide("trend", "account-42") == Decision(True, "canary", "green", 2)
    flags.configure("trend", enabled=True, active="green", actor="ops", reason="promote")
    assert flags.decide("trend", "account-42") == Decision(True, "active", "green", 3)
    flags.configure("trend", enabled=True, active="green", canary_bps=10_000, actor="ops", reason="rollback")
    assert flags.decide("trend", "account-42") == Decision(True, "canary", "blue", 4)


def test_halt_overrides_flags_until_explicit_resume(tmp_path: Path) -> None:
    path = tmp_path / "rollout.sqlite"
    flags = RolloutStore(path)
    flags.configure("alpha", enabled=True, actor="editor", reason="pilot")
    flags.halt(actor="operator", reason="bad feed")
    reopened = RolloutStore(path)
    reopened.configure("beta", enabled=True, actor="editor", reason="next")
    reopened.configure("alpha", enabled=False, actor="editor", reason="disable")
    for strategy in ("alpha", "beta", "missing"):
        assert flags.decide(strategy, "acct") == Decision(False, "halted", None, 4)
    with pytest.raises(ValueError, match="stale_revision"):
        flags.resume(actor="operator", reason="old snapshot", expected_revision=2)
    assert reopened.decide("beta", "acct").reason == "halted"
    assert flags.resume(actor="operator", reason="feed restored", expected_revision=4) == 5
    assert reopened.decide("alpha", "acct") == Decision(False, "disabled", None, 5)
    assert reopened.decide("beta", "acct") == Decision(True, "active", "blue", 5)
    changes = reopened.history()
    assert [x.revision for x in changes] == [1, 2, 3, 4, 5]
    assert [x.action for x in changes] == ["configure", "halt", "configure", "configure", "resume"]
    assert changes[1].actor == "operator" and changes[1].reason == "bad feed" and changes[1].strategy is None
    assert changes[0].enabled is True and changes[3].enabled is False
    assert all(x.ts_ns > 0 for x in changes)


def test_only_one_concurrent_writer_can_apply_the_same_revision(tmp_path: Path) -> None:
    flags = RolloutStore(tmp_path / "rollout.sqlite")
    start = Barrier(2, timeout=5)

    def configure(active: Color) -> str:
        start.wait()
        try:
            flags.configure("a", enabled=True, active=active, actor="ops", reason="promote", expected_revision=0)
        except ValueError as error:
            return str(error)
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(configure, "blue"), pool.submit(configure, "green")]
        assert sorted(x.result(timeout=10) for x in outcomes) == ["ok", "stale_revision"]
    assert len(flags.history()) == 1


@pytest.mark.parametrize("bps", [-1, 10_001, True, 2.5])
def test_invalid_configuration_never_enters_history(tmp_path: Path, bps: object) -> None:
    flags = RolloutStore(tmp_path / "rollout.sqlite")
    with pytest.raises(ValueError, match="invalid_canary_bps"):
        flags.configure("a", enabled=True, canary_bps=cast(int, bps), actor="ops", reason="pilot")
    with pytest.raises(ValueError, match="invalid_rollout"):
        flags.configure("a", enabled=True, active=cast(Color, "yellow"), actor="ops", reason="pilot")
    with pytest.raises(ValueError, match="invalid_label"):
        flags.halt(actor="ops", reason=" ")
    with pytest.raises(ValueError, match="invalid_label"):
        flags.decide("a", "b\0c")
    assert flags.history() == []


def test_missing_config_fails_closed_without_recreating_database(tmp_path: Path) -> None:
    path = tmp_path / "rollout.sqlite"
    flags = RolloutStore(path)
    flags.configure("live", enabled=True, actor="ops", reason="pilot")
    path.rename(tmp_path / "moved.sqlite")
    assert flags.decide("live", "acct") == Decision(False, "controls_unavailable", None, 0)
    assert not path.exists()
