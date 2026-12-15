"""Independent reference prices and reviewable signals with no live trading or access changes."""

import json
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from trades.api.identity import Policy, load_policy
from trades.controls.reconciliation import Record
from trades.controls.retention import Quote, QuoteStore
from trades.controls.surveillance import Attestation, Disposition, Execution, Rules, grants, report, review_access


def _fill(**changes: Any) -> Record:
    return Record.model_validate(
        {
            "kind": "fill",
            "venue": "paper",
            "account": "a",
            "ref": "1",
            "symbol": "SOL/USDC",
            "quantity": "2",
            "price": "100",
            "side": "BUY",
            **changes,
        }
    )


def _execution(**changes: Any) -> Execution:
    return Execution.model_validate({"fill": _fill(), "at": 100, "quote_at": 99, "bid": "99", "ask": "100", **changes})


def test_historical_quotes_are_aligned_by_symbol_timestamp_and_venue(tmp_path: Path) -> None:
    store = QuoteStore(tmp_path / "quotes.db")
    for tick in (
        Quote("SOL/USDC", "A", 96 * 10**9, Decimal(95), Decimal(96)),  # superseded
        Quote("SOL/USDC", "A", 99 * 10**9, Decimal(99), Decimal(101)),
        Quote("SOL/USDC", "B", 99 * 10**9, Decimal(98), Decimal(100)),
        Quote("SOL/USDC", "C", 90 * 10**9, Decimal(50), Decimal(60)),  # stale
        Quote("SOL/USDC", "D", 100 * 10**9 + 1, Decimal(30), Decimal(31)),  # future
    ):
        assert store.append(tick)
    ticks = store.query("SOL/USDC")
    ticks.append(Quote("BTC/USD", "A", 100 * 10**9, Decimal(1), Decimal(2)))
    buy = Execution.from_quotes(_fill(price="101"), at=100, quotes=ticks)
    sell = Execution.from_quotes(_fill(ref="2", price="98", side="SELL"), at=100, quotes=ticks)
    assert buy.benchmark_venue == "B" and sell.benchmark_venue == "A"
    output = report([buy, sell])
    assert output["summary"]["shortfall_by_symbol"] == {"SOL/USDC": "4"}
    assert [row["adverse_bps"] for row in output["executions"]] == ["100.000000", "101.010101"]
    assert [alert["reason"] for alert in output["alerts"]] == ["adverse_execution"] * 2
    with pytest.raises(ValueError, match="ambiguous_market_quote"):
        Execution.from_quotes(
            _fill(),
            at=100,
            quotes=[
                Quote("SOL/USDC", "A", 99 * 10**9, Decimal(98), Decimal(100)),
                Quote("SOL/USDC", "A", 99 * 10**9, Decimal(98), Decimal(101)),
            ],
        )


def test_bps_boundary_and_exact_shortfall_by_symbol() -> None:
    with localcontext() as context:
        context.prec = 5
        output = report(
            [
                _execution(fill=_fill(price="100.25")),
                _execution(fill=_fill(ref="2", price="100.250000000000000001")),
                _execution(fill=_fill(ref="3", price="98", symbol="BTC/USD"), multiplier="0.5"),
            ]
        )
    assert [alert["reason"] for alert in output["alerts"]] == ["adverse_execution"]
    assert output["summary"]["shortfall_by_symbol"] == {"SOL/USDC": "1.000000000000000002", "BTC/USD": "-2.0"}
    assert output["executions"][1]["adverse_bps"] == "25.000000"


def test_missing_or_stale_quote_never_counts_as_zero_cost() -> None:
    no_reference = Execution.from_quotes(_fill(), at=100, quotes=[])
    old = _execution(fill=_fill(ref="2"), quote_at=90)
    output = report([no_reference, old])
    assert [alert["reason"] for alert in output["alerts"]] == ["missing_quote", "stale_quote"]
    assert output["summary"]["shortfall_by_symbol"] == {}
    assert output["summary"]["benchmarked"] == 0
    assert all(row["adverse_bps"] is None for row in output["executions"])
    for values in ({"quote_at": 101}, {"bid": "101"}, {"bid": None}, {"quote_at": None}):
        with pytest.raises(ValueError):
            _execution(**values)


def test_reversal_and_velocity_boundaries_distinct_counterparty() -> None:
    first = _execution(counterparty="a")
    second = _execution(fill=_fill(ref="2", side="SELL"), at=101, bid="100", ask="101")
    third = _execution(fill=_fill(ref="3", account="other"), at=101)
    output = report([first, first, second, third], rules=Rules(max_fills_60s=1))
    assert output["summary"]["duplicates"] == 1 and output["summary"]["fills"] == 3
    assert [item["reason"] for item in output["alerts"]] == ["self_trade", "rapid_reversal", "high_velocity"]
    assert output["alerts"][1]["related"] == first.fill.key
    edge = _execution(fill=_fill(ref="end"), at=160, quote_at=160)
    assert not report([_execution(), edge], rules=Rules(max_fills_60s=1))["alerts"]
    with pytest.raises(ValueError, match="conflicting_execution"):
        report([first, _execution()])
    with pytest.raises(ValueError, match="out_of_order_execution"):
        report([second, first])


def test_alert_disposition_requires_distinct_reviewer_and_original_evidence() -> None:
    trade = _execution(counterparty="a")
    alert = report([trade])["alerts"][0]
    resolved = Disposition(alert_id=alert["id"], reviewer="ops", decision="escalate", at=102, ticket="INC-3")
    after = report([trade], reviews=[resolved])
    assert after["summary"]["pending"] == 0 and after["alerts"][0]["review"]["ticket"] == "INC-3"
    with pytest.raises(ValueError, match="invalid_disposition"):
        report([trade], reviews=[resolved.model_copy(update={"reviewer": "a"})])
    with pytest.raises(ValueError, match="unknown_alert"):
        report([trade], rules=Rules(max_age_s=10), reviews=[resolved])
    with pytest.raises(ValueError, match="duplicate_disposition"):
        report([trade], reviews=[resolved, resolved])


def _policy(*, venue: str = "paper") -> Policy:
    return load_policy(
        json.dumps(
            {
                "tenants": {"desk": {"limit": 10, "exchanges": [venue]}},
                "clients": {"service-A": {"tenant": "desk", "scopes": ["trades:read"]}},
                "subjects": {
                    "operator-B": {
                        "tenant": "desk",
                        "scopes": ["trades:write"],
                        "client_id": "agent-C",
                        "kind": "person",
                    }
                },
                "issuer": "https://issuer.invalid",
                "audience": "test",
                "keys": {"policy-example": "/unused/placeholder.pub"},
            }
        )
    )


def test_review_access_tracks_changed_scope_expiry_and_revoke_requests() -> None:
    policy = _policy()
    grant, other = grants(policy)
    retain = Attestation(grant_id=grant.id, reviewer="independent", decision="retain", at=100, ticket="I-2")
    revoke = Attestation(grant_id=other.id, reviewer="independent", decision="revoke", at=99, ticket="I-1")
    assert review_access(policy, [], at=100)["summary"] == {"unreviewed": 2}
    active = review_access(policy, [retain, revoke], at=101, valid_for_s=2)
    assert active["summary"] == {"retained": 1, "revocation_required": 1}
    assert review_access(policy, [retain, revoke], at=102, valid_for_s=2)["summary"] == {
        "expired": 1,
        "revocation_required": 1,
    }
    changed = review_access(_policy(venue="new-venue"), [retain], at=102)
    assert changed["summary"] == {"unreviewed": 2} and changed["unmatched"] == [grant.id]
    encoded = json.dumps(active)
    assert all(
        label not in encoded for label in ("service-A", "operator-B", "agent-C", "placeholder.pub", "issuer.invalid")
    )
    with pytest.raises(ValueError, match="self_attestation"):
        name = "operator-B" if grant.kind == "person" else "service-A"
        review_access(policy, [retain.model_copy(update={"reviewer": name})], at=101)
    with pytest.raises(ValueError, match="duplicate_or_future"):
        review_access(policy, [retain], at=99)
    with pytest.raises(ValueError, match="duplicate_or_future"):
        review_access(policy, [retain, retain], at=101)
