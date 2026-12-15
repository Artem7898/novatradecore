"""Reproduce offline accounting independently of the database, clock and input order."""

import json
from decimal import ROUND_DOWN, ROUND_UP, Decimal, Inexact, localcontext
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trades.adapters.uniswap_v2 import Swap
from trades.domain.money import calculate_notional
from trades.schemas.requests import TradeSchemaIn
from trades.services.reconcile_dex import canonical_json, metadata, reconcile

FIXTURES = Path(__file__).parent / "fixtures" / "uniswap_v2"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_bytes())
CLEAN = json.loads((FIXTURES / "clean.json").read_bytes())
ANOMALIES = json.loads((FIXTURES / "anomalies.json").read_bytes())


@pytest.mark.parametrize("filename", ["clean.json", "anomalies.json"])
def test_reference_replay(filename):
    data = (FIXTURES / filename).read_bytes()
    fixture = MANIFEST["files"][filename]
    assert sha256(data).hexdigest() == fixture["sha256"]
    assert {k: MANIFEST[k] for k in metadata()} == metadata()
    report = reconcile(json.loads(data), source_kind="synthetic")
    assert report["source_kind"] == "synthetic" and report["chain_verified"] is False
    for name, count in fixture["expected"].items():
        if isinstance(count, int):
            assert report["counts"][name] == count
    digest = report.pop("report_sha256")
    assert digest == sha256(canonical_json(report).encode("ascii")).hexdigest() == fixture["report_sha256"]


def test_preserve_each_abi_word_and_exact_financial_values():
    report = reconcile(CLEAN)
    assert report["ok"] and not report["api_compatible"]
    assert report["counts"]["exact_observations"] == 4
    assert report["source_kind"] == "unverified"
    rows = report["observations"]
    assert len({r["event_id"] for r in rows}) == 4
    assert [r["occurrences"] for r in rows] == [2, 1, 1, 1]
    expected = MANIFEST["files"]["clean.json"]["expected"]["events"]
    for row, event, log in zip(rows, expected, CLEAN[:4], strict=True):
        assert row["exact"] and not row["conflict"] and not row["reorg"]
        assert row["side"] == event["side"]
        assert row["price"] == event["price"]
        assert Decimal(row["quantity_weth"]) == Decimal(event["quantity_weth"])
        assert Decimal(row["quote_usdc"]) == Decimal(event["quote_usdc"])
        assert row["api_status"] == event["api_status"]
        raw = row["amounts_raw"]
        amounts = [raw[k] for k in ("amount0In", "amount1In", "amount0Out", "amount1Out")]
        assert all(isinstance(a, str) for a in amounts)
        assert "0x" + "".join(f"{int(a):064x}" for a in amounts) == log["data"]


def test_compatible_subset_matches_the_actual_ingest_contract_without_posting():
    report = reconcile(CLEAN[:2])
    assert report["ok"] and report["api_compatible"]
    for row in report["observations"]:
        price = Fraction(row["price"])
        trade = TradeSchemaIn(
            symbol="WETH/USDC",
            side=row["side"],
            price=format(Decimal(price.numerator) / price.denominator, "f"),
            quantity=row["quantity_weth"].rstrip("0").rstrip("."),
            exchange_id="uniswap-v2-ethereum",
            trade_id=row["event_id"],
        )
        assert calculate_notional(trade.price, trade.quantity) == Decimal(row["quote_usdc"])


def test_quarantines_all_forks_and_variants_without_first_or_last_winner():
    report = reconcile(ANOMALIES)
    assert not report["ok"] and not report["api_compatible"]
    assert report["counts"]["unique"] == 5 and report["counts"]["reorg"] == 3
    assert report["counts"]["exact_observations"] == 7
    assert report["competing_heights"] == [ANOMALIES[4]["blockNumber"]]
    assert report["rejected"] == [
        {"reason": "invalid_hex_data", "sha256": sha256(canonical_json(ANOMALIES[6]).encode()).hexdigest()}
    ]
    variants = [row for row in report["observations"] if row["conflict"]]
    assert len(variants) == 2 and variants[0]["event_id"] == variants[1]["event_id"]
    assert len({row["quote_usdc"] for row in variants}) == 2
    assert sum(row["reorg"] for row in report["observations"]) == 4
    assert report["counts"]["api_exact"] == report["counts"]["uncontested"] == 1


@pytest.mark.parametrize(
    ("changes", "conflicts", "reorg"),
    [
        ({"removed": True}, 0, 1),
        ({"blockHash": "0x" + "ff" * 32}, 1, 1),
        ({"blockNumber": "0x111"}, 1, 1),
        ({"transactionIndex": "0x3", "logIndex": "0x2"}, 2, 0),
        ({"transactionHash": "0x" + "cc" * 32, "transactionIndex": "0x2"}, 2, 0),
        ({"transactionHash": "0x" + "cc" * 32, "logIndex": "0x2"}, 2, 0),
        ({"blockNumber": "0x111", "blockHash": "0x" + "ff" * 32, "logIndex": "0x9"}, 0, 2),
    ],
)
def test_provenance_and_block_level_positions(changes, conflicts, reorg):
    variant = {**CLEAN[0], **changes}
    report = reconcile([CLEAN[0], variant, variant])
    assert not report["ok"]
    assert report["counts"]["duplicates"] == 1
    assert report["counts"]["conflicts"] == conflicts
    assert report["counts"]["reorg"] == reorg
    assert report["counts"]["uncontested"] == 0


def test_known_transaction_order_must_agree_with_block_log_order():
    later_log = {**CLEAN[1], "transactionHash": "0x" + "44" * 32, "transactionIndex": "0x0"}
    report = reconcile([later_log, CLEAN[0]])
    assert not report["ok"] and report["counts"]["conflicts"] == 2
    assert reconcile([{**later_log, "transactionIndex": "0x2"}, CLEAN[0]])["ok"]


def test_absent_optional_metadata_cannot_silently_overwrite_evidence():
    copy = CLEAN[0].copy()
    del copy["transactionIndex"]
    assert reconcile([copy, copy])["counts"]["duplicates"] == 1
    assert reconcile([copy, CLEAN[0]])["counts"]["conflicts"] == 1


def test_removal_quarantines_entire_observed_block_and_not_next_height():
    report = reconcile([{**CLEAN[0], "removed": True}, CLEAN[1], CLEAN[2]])
    assert not report["ok"] and report["counts"]["reorg"] == 2
    assert report["counts"]["uncontested"] == 1


def test_invalid_records_fail_closed_without_echoing_untrusted_input():
    report = reconcile([None, "untrusted", {"unexpected": True}])
    assert not report["ok"] and not report["api_compatible"]
    assert report["counts"]["rejected"] == 3 and not report["observations"]
    assert "untrusted" not in canonical_json(report)
    with pytest.raises(ValueError):
        reconcile([])
    with pytest.raises(ValueError):
        reconcile(CLEAN, source_kind="verified")


def test_exactness_failure_is_not_reported_as_success():
    with patch.object(Swap, "quantity", new_callable=PropertyMock, return_value=Decimal("1.000000000000000001")):
        report = reconcile(CLEAN[:1])
    assert not report["ok"] and not report["api_compatible"]
    assert report["counts"]["exact_observations"] == 0
    assert not report["observations"][0]["exact"]


def test_preserve_maximum_uint256_in_report_across_decimal_contexts():
    maximum = 2**256 - 1
    log = {**CLEAN[0], "data": "0x" + f"{maximum:064x}{0:0128x}{maximum:064x}"}
    report = reconcile([log])
    assert report["ok"] and not report["api_compatible"]
    assert report["counts"]["unsupported_range"] == 1
    assert report["observations"][0]["amounts_raw"]["amount1Out"] == str(maximum)
    for digits, mode in [(6, ROUND_UP), (28, ROUND_DOWN)]:
        with localcontext() as ctx:
            ctx.prec = digits
            ctx.rounding = mode
            ctx.traps[Inexact] = True
            assert reconcile([log]) == report


@settings(max_examples=30)
@given(st.permutations(CLEAN + ANOMALIES))
def test_permutations_are_byte_identical(logs):
    assert canonical_json(reconcile(logs)) == canonical_json(reconcile(CLEAN + ANOMALIES))
