"""Exact quotes, legal holds, rollback on failed readback and independent recovery."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from trades.controls.retention import Quote, QuoteStore
from trades.controls.rollout import RolloutStore


def _point(at: int, venue: str = "A", symbol: str = "SOL/USDC") -> Quote:
    return Quote(symbol, venue, at, Decimal("150.000000000000000001"), Decimal("150.1"))


def test_time_series_orders_ticks_exactly_across_venues_and_restarts(tmp_path: Path) -> None:
    path = tmp_path / "series.sqlite"
    db = QuoteStore(path)
    rows = [_point(1), _point(2), _point(2, "B"), _point(3)]
    with localcontext() as ctx:
        ctx.prec = 5
        for row in reversed(rows):
            assert db.append(row)
        assert not db.append(replace(rows[0], ask=Decimal("150.1000")))
    with pytest.raises(ValueError, match="quote_conflict"):
        db.append(replace(rows[0], ask=Decimal("152")))
    assert QuoteStore(path).query("SOL/USDC") == rows
    assert db.query("SOL/USDC", start_ns=2, end_ns=3) == rows[1:3]
    assert db.query("SOL/USDC", venue="B") == [rows[2]]
    assert not db.query("SOL/USDC", start_ns=3, end_ns=3)
    with pytest.raises(ValueError, match="invalid_interval"):
        db.query("SOL/USDC", start_ns=3, end_ns=2)


def test_hold_protects_existing_and_future_quotes_and_restore_is_idempotent(tmp_path: Path) -> None:
    store_path = tmp_path / "series.sqlite"
    path = tmp_path / "history.jsonl"
    db = QuoteStore(store_path)
    old, retained, on_cutoff = _point(1), _point(1, symbol="A/USD"), _point(2)
    db.append(old)
    db.append(retained)
    db.set_hold("A/USD", True, actor="reviewer", reason="pending case")
    db = QuoteStore(store_path)
    assert db.active_holds() == ("A/USD",)
    second = _point(1, "B", "A/USD")
    db.append(second)
    db.append(on_cutoff)
    archived = db.archive(path, before_ns=2, actor="operator")
    assert archived and archived.count == 1 and archived.before_ns == 2
    assert archived.sha256 == sha256(path.read_bytes()).hexdigest()
    assert db.query("A/USD") == [retained, second]
    assert db.query("SOL/USDC") == [on_cutoff]
    assert b"A/USD" not in path.read_bytes()
    empty = tmp_path / "empty.jsonl"
    assert db.archive(empty, before_ns=2, actor="operator") is None
    assert not empty.exists()
    assert not db.append(old)
    with pytest.raises(ValueError, match="quote_conflict"):
        db.append(replace(old, ask=Decimal("151.01")))
    assert db.query("SOL/USDC") == [on_cutoff]
    assert db.restore(path, expected_sha256=archived.sha256, actor="operator") == 1
    assert db.restore(path, expected_sha256=archived.sha256, actor="operator") == 0
    assert db.query("SOL/USDC") == [old, on_cutoff]
    db.set_hold("A/USD", False, actor="reviewer", reason="case closed")
    assert db.active_holds() == ()
    second_archive = db.archive(tmp_path / "second.jsonl", before_ns=2, actor="operator")
    assert second_archive and second_archive.count == 3 and not db.query("A/USD")
    history = db.history()
    assert [e.action for e in history] == ["hold", "archive", "restore", "restore", "release", "archive"]
    assert history[1].sha256 == archived.sha256 and history[0].reason == "pending case"
    assert history[-1].actor == "operator" and history[-1].count == 3


def test_restore_conflict_or_corruption_cannot_partially_recover(tmp_path: Path) -> None:
    source = QuoteStore(tmp_path / "source.sqlite")
    first, last = _point(1), _point(2)
    source.append(first)
    source.append(last)
    path = tmp_path / "history.jsonl"
    receipt = source.archive(path, before_ns=3, actor="ops")
    assert receipt
    other = QuoteStore(tmp_path / "other.sqlite")
    conflicting = replace(last, bid=Decimal("149"))
    other.append(conflicting)
    with pytest.raises(ValueError, match="quote_conflict"):
        other.restore(path, expected_sha256=receipt.sha256, actor="ops")
    assert other.query(first.symbol) == [conflicting] and not other.history()
    restored = QuoteStore(tmp_path / "restored.sqlite")
    assert restored.restore(path, expected_sha256=receipt.sha256, actor="ops") == 2
    assert restored.query(first.symbol) == [first, last]
    path.write_bytes(path.read_bytes()[:-3])
    with pytest.raises(ValueError, match="archive_checksum_mismatch"):
        source.restore(path, expected_sha256=receipt.sha256, actor="ops")
    assert not source.query(first.symbol)


def test_hot_prices_survive_failed_archive_or_readback(tmp_path: Path) -> None:
    db = QuoteStore(tmp_path / "series.sqlite")
    q = _point(10)
    db.append(q)
    path = tmp_path / "history.jsonl"
    path.write_bytes(b"already present")
    with pytest.raises(FileExistsError):
        db.archive(path, before_ns=11, actor="ops")
    assert path.read_bytes() == b"already present"
    with (
        patch("trades.controls.retention._read", return_value=[]),
        pytest.raises(ValueError, match="archive_readback_failed"),
    ):
        db.archive(tmp_path / "partial.jsonl", before_ns=11, actor="ops")
    assert db.query(q.symbol) == [q] and db.history() == []


def test_concurrent_identical_ticks_have_one_insert(tmp_path: Path) -> None:
    db = QuoteStore(tmp_path / "series.sqlite")
    q = _point(10)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(db.append, [q] * 8)) == 1
    assert db.query(q.symbol) == [q]


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-1", "0", "1E-19", "1E20"])
def test_invalid_price_and_clock(invalid: str) -> None:
    with pytest.raises(ValueError, match="invalid_price"):
        replace(_point(1), bid=Decimal(invalid))
    with pytest.raises(ValueError, match="crossed_quote"):
        replace(_point(1), ask=Decimal(1))
    with pytest.raises(ValueError, match="invalid_timestamp"):
        _point(-1)


def test_stores_cannot_reuse_each_others_files(tmp_path: Path) -> None:
    a, b = tmp_path / "rollout.sqlite", tmp_path / "quotes.sqlite"
    RolloutStore(a)
    QuoteStore(b)
    with pytest.raises(ValueError, match="wrong_rollout_database"):
        RolloutStore(b)
    with pytest.raises(ValueError, match="wrong_quote_database"):
        QuoteStore(a)


def test_bounded_archive_can_resume_without_hiding_other_rows(tmp_path: Path) -> None:
    db = QuoteStore(tmp_path / "series.sqlite")
    for at in (4, 2, 0, 1, 3):
        db.append(_point(at))
    with patch("trades.controls.retention._BATCH", 2):
        first = db.archive(tmp_path / "first.jsonl", before_ns=3, actor="ops")
        assert first and first.count == 2
        assert db.query("SOL/USDC") == [_point(2), _point(3), _point(4)]
        second = db.archive(tmp_path / "second.jsonl", before_ns=3, actor="ops")
        assert second and second.count == 1
        assert db.query("SOL/USDC") == [_point(3), _point(4)]


def test_restore_validates_version_order_and_encoding_even_if_hash_matches(tmp_path: Path) -> None:
    store = QuoteStore(tmp_path / "series.sqlite")
    path = tmp_path / "bad.jsonl"
    header = b'{"format":"novatradecore.quotes","version":1}\n'
    for bad in (
        header,
        b"{}\n" + _point(1).line(),
        header + b"{}\n",
        header + _point(2).line() + _point(1).line(),
        header + _point(1).line() * 2,
        header + _point(1).line().replace(b"150.1", b"150.1000"),
        header + _point(1).line().replace(b"150.1", b"bad"),
    ):
        path.write_bytes(bad)
        with pytest.raises(ValueError, match="invalid_archive"):
            store.restore(path, expected_sha256=sha256(bad).hexdigest(), actor="ops")
    assert store.history() == [] and store.query("SOL/USDC") == []


def test_invalid_hold_actor_rolls_back_the_change(tmp_path: Path) -> None:
    store = QuoteStore(tmp_path / "series.sqlite")
    with pytest.raises(ValueError, match="invalid_label"):
        store.set_hold("SOL/USDC", True, actor="", reason="investigation")
    assert not store.active_holds()
    assert not store.history()
    for construct in (RolloutStore, QuoteStore):
        with pytest.raises(ValueError, match="persistent_path_required"):
            construct(":memory:")
