"""Synthetic replay only. Tests require neither ORM access nor a network."""

import json
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from trades.services.risk_v2 import Limits, Observation, Review, Revision, backtest, check_history

_FIX = Path(__file__).parent / "fixtures" / "risk_v2"
_RISK = Path(__file__).resolve().parents[1] / "infra" / "risk"
_POLICY = _RISK / "limits-v2.0.0.json"
_HISTORY = _RISK / "revisions.json"
_EVENTS = _FIX / "events.json"
_REVIEWS = _FIX / "reviews.json"


def _limits(**changes: Any) -> Limits:
    return Limits.model_validate({**json.loads(_POLICY.read_text()), **changes})


def _event(number: int = 0, /, **changes: Any) -> Observation:
    return Observation.model_validate({**json.loads(_EVENTS.read_text())[number], **changes})


def _command(*extra: str) -> dict[str, Any]:
    output = StringIO()
    call_command(
        "backtest_risk_v2", str(_EVENTS), "--policy", str(_POLICY), "--history", str(_HISTORY), *extra, stdout=output
    )
    return json.loads(output.getvalue())


def test_policy_version_and_journal_integrity() -> None:
    history = [Revision.model_validate(row) for row in json.loads(_HISTORY.read_text())]
    assert _limits().version == "risk-v2.0.0"
    assert _limits().digest == "72d4ac13bcb7c5dde4b023771a4461fceb869539de76fc51bd79e2d9448bee20"
    check_history(_limits(), history)
    for changed in (_limits(max_quantity="101"), _limits(version="risk-v2.1.0")):
        with pytest.raises(ValueError, match="unregistered_policy"):
            check_history(changed, history)
    with pytest.raises(ValueError, match="invalid_policy_history"):
        check_history(_limits(), history + history)


@pytest.mark.parametrize(
    ("limits", "rule", "count"),
    [
        ({"kill_switch": True}, "kill_switch", 1),
        ({"max_quantity": "9"}, "quantity", 1),
        ({"max_notional_usd": "999", "review_notional_usd": "900"}, "notional_usd", 1),
        ({"max_exposure_usd": "5999"}, "exposure_usd", 2),
        ({"max_concentration_bps": 599}, "concentration_bps", 2),
        ({"max_trades_60s": 1}, "trades_60s", 2),
        ({"max_daily_trades": 1}, "daily_trades", 2),
        ({"max_daily_notional_usd": "5999"}, "daily_notional_usd", 2),
        ({"max_fx_age_s": 0}, "fx_age_s", 1),
    ],
)
def test_block_limits_pre_and_post(limits: dict[str, Any], rule: str, count: int) -> None:
    result = backtest(_limits(**limits), [_event(i) for i in range(count)], [])["decisions"][-1]
    assert result["verdict"] == "block"
    assert result["post"]["action"] == "breach"
    assert result["pre"]["reasons"] == result["post"]["reasons"] == [rule]


def test_boundaries_and_manual_review() -> None:
    policy = _limits(max_notional_usd="1000", review_notional_usd="1000", max_quantity="10", max_concentration_bps=100)
    result = backtest(policy, [_event()], [])["decisions"][0]
    assert result["verdict"] == "review" and result["post"]["action"] == "ok"
    reviewed = _command("--reviews", str(_REVIEWS))
    assert reviewed["counts"] == {"allow": 1, "approved_shadow": 1, "block": 2, "review": 1, "post_breaches": 3}
    assert reviewed["decisions"][1]["review"]["ticket"] == "DEMO-1"
    assert reviewed == _command("--reviews", str(_REVIEWS))
    assert _command("--kill-switch")["counts"]["block"] == 5
    with pytest.raises(CommandError, match="unmatched_review"):
        _command("--kill-switch", "--reviews", str(_REVIEWS))


def test_reviews_cannot_override_blocks_or_be_reused() -> None:
    event = _event(1)
    limits = _limits(kill_switch=True)
    digest = backtest(limits, [event], [])["decisions"][0]["decision_sha256"]
    values = json.loads(_REVIEWS.read_text())[0]
    override = Review.model_validate({**values, "decision_sha256": digest})
    with pytest.raises(ValueError, match="invalid_review"):
        backtest(limits, [event], [override])
    with pytest.raises(ValueError, match="duplicate_review"):
        backtest(limits, [event], [override, override])
    decline = Review.model_validate({**values, "action": "decline"})
    assert backtest(_limits(), [_event(), event], [decline])["counts"]["declined"] == 1


def test_actual_fills_and_equity_breaches() -> None:
    report = _command()
    last = report["decisions"][-1]
    assert last["verdict"] == "review"
    assert last["post"]["reasons"] == ["notional_usd", "daily_loss_usd", "drawdown_bps"]
    depeg = report["decisions"][2]
    assert depeg["pre"]["reasons"] == ["depeg_bps"]
    checks = {item["rule"]: item for item in depeg["pre"]["checks"]}
    assert checks["notional_usd"]["numerator"] == "970.00"
    assert checks["depeg_bps"]["numerator"] == "300.00"


def test_window_day_and_account_isolation() -> None:
    first = _event()
    at = first.timestamp_s + 60
    boundary = _event(1, timestamp_s=at, fx_timestamp_s=at)
    policy = _limits(max_trades_60s=1, max_daily_trades=1)
    assert backtest(policy, [first, boundary], [])["decisions"][1]["pre"]["reasons"] == ["daily_trades"]
    tomorrow = _event(1, timestamp_s=at + 86400, fx_timestamp_s=at + 86400)
    for other in (tomorrow, _event(1, account="different")):
        assert backtest(policy, [first, other], [])["decisions"][1]["verdict"] == "review"


def test_replay_identity_and_order() -> None:
    assert backtest(_limits(), [_event(), _event()], [])["counts"]["duplicates"] == 1
    with pytest.raises(ValueError, match="event_conflict"):
        backtest(_limits(), [_event(), _event(fill_quantity="1")], [])
    with pytest.raises(ValueError, match="out_of_order"):
        backtest(_limits(), [_event(1), _event()], [])


def test_input_validation_and_duplicate_json_keys(tmp_path: Path) -> None:
    for bad in ({"fx_usd": 0.99}, {"fx_usd": "1e-1"}, {"fx_timestamp_s": _event().timestamp_s + 1}):
        with pytest.raises(ValueError):
            _event(**bad)
    invalid = tmp_path / "review.json"
    invalid.write_text('[{"action":"decline","action":"approve"}]')
    with pytest.raises(CommandError, match="invalid_risk_input"):
        _command("--reviews", str(invalid))


def test_sell_reduces_exposure_and_usd_must_be_at_par() -> None:
    trade = _event(1).trade.model_dump(mode="json")
    trade.update(symbol="SOL/USD", side="SELL", quantity="10")
    with pytest.raises(ValueError):
        _event(1, trade=trade, fx_usd="1.01")
    sale = _event(1, trade=trade, fill_quantity="10")
    report = backtest(_limits(max_exposure_usd="1000"), [_event(), sale], [])
    checks = {check["rule"]: check for check in report["decisions"][1]["post"]["checks"]}
    assert checks["exposure_usd"]["numerator"] == "0"
    assert checks["daily_notional_usd"]["numerator"] == "2000"
