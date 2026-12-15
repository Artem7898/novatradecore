"""Reconcile independent records without changing the underlying books."""

from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from trades.controls.reconciliation import BreakQueue, Record

_BASE = {"account": "book1", "venue": "paper", "symbol": "SOL/USDC", "quantity": "2"}


def _fill(**changes: Any) -> Record:
    return Record.model_validate(
        {**_BASE, "kind": "fill", "ref": "f1", "side": "BUY", "price": "150.25", "order_id": "o1", **changes}
    )


def test_periodic_snapshot_and_mixed_missing_references() -> None:
    order = Record.model_validate(
        {**_BASE, "kind": "order", "ref": "o1", "side": "BUY", "filled": "2", "status": "FILLED"}
    )
    partly = order.model_copy(update={"filled": Decimal("1.5"), "status": "PARTIALLY_FILLED"})
    balance = Record(
        kind="balance",
        venue="paper",
        account="book1",
        ref="USDC",
        symbol="USDC",
        quantity=Decimal(12),
        available=Decimal(10),
    )
    position = Record(
        kind="position", venue="paper", account="book1", ref="SOL", symbol="SOL", quantity=Decimal("-0.1")
    )
    q = BreakQueue()
    local = [order, position, balance, _fill(), _fill(ref="missing")]
    venue = [
        partly,
        position.model_copy(update={"quantity": Decimal("0.1")}),
        balance.model_copy(update={"available": Decimal(9)}),
        _fill(price="150.2500"),
        _fill(account="book2"),
    ]
    breaks = q.periodic(local, venue, at=100)
    assert len(breaks) == 5
    assert {diff.field: diff.delta for case in breaks for diff in case.differences} == {
        "quantity": "0.2",
        "available": "-1",
        "missing_venue": None,
        "missing_local": None,
        "filled": "-0.5",
        "status": None,
    }
    assert q.periodic([], [], at=101) == []
    assert len(q.pending) == 5  # Neither side observed the affected keys.


def test_review_and_restart(tmp_path: Path) -> None:
    q = BreakQueue()
    fill = _fill()
    case = q.event(fill, None, at=1)
    assert case is not None and case.state == "open"
    assert q.assign(case.id, owner="ops", at=2).state == "in_review"
    with pytest.raises(ValueError, match="independent_review"):
        q.resolve(case.id, reviewer="supervisor", ticket="CASE-2", at=3)
    path = tmp_path / "journal.json"
    q.save(path)
    restored = BreakQueue.load(path)
    assert restored.pending == q.pending
    assert restored.event(fill, fill, at=3) is None
    assert restored.pending[0].state == "matched"
    with pytest.raises(ValueError, match="independent_review"):
        restored.resolve(case.id, reviewer="ops", ticket="CASE-2", at=4)
    done = restored.resolve(case.id, reviewer="supervisor", ticket="CASE-2", at=4)
    assert done.state == "resolved" and not restored.pending
    restored.save(path)
    reopened = BreakQueue.load(path)
    assert reopened.cases == (done,) and reopened.journal == restored.journal
    assert reopened.event(fill, fill, at=5) is None and not reopened.pending
    issue = reopened.event(None, fill, at=6)
    assert issue and issue.id == case.id and issue.opened_at == 6 and issue.owner is None
    path.write_bytes(path.read_bytes().replace(b"CASE-2", b"CASE-3"))
    with pytest.raises(ValueError, match="digest_mismatch"):
        BreakQueue.load(path)


def test_failed_or_skipped_poll_does_not_advance_schedule(tmp_path: Path) -> None:
    def unavailable() -> tuple[list[Record], list[Record]]:
        raise OSError("source_not_ready")

    queue = BreakQueue()
    assert queue.run_due(lambda: ([_fill()], [_fill()]), at=100) == []
    path = tmp_path / "checkpoint"
    queue.save(path)
    queue = BreakQueue.load(path)
    assert queue.run_due(unavailable, at=399) is None
    with pytest.raises(OSError):
        queue.run_due(unavailable, at=400)
    assert queue.run_due(lambda: ([_fill()], []), at=400)
    assert queue.run_due(unavailable, at=500) is None
    with pytest.raises(ValueError, match="invalid_schedule"):
        queue.run_due(unavailable, at=500, every_s=0)


def test_batch_rejects_duplicates_and_stale_or_ambiguous_updates_atomically() -> None:
    q = BreakQueue()
    base = _fill()
    q.event(base, base, at=20)
    for changed, at in [(_fill(price="1"), 20), (_fill(), 19)]:
        with pytest.raises(ValueError):
            q.periodic([base, _fill(ref="other")], [changed], at=at)
        assert not q.pending and len(q.journal) == 1
    with pytest.raises(ValueError, match="duplicate_reference"):
        q.periodic([base, base], [base], at=21)
    with pytest.raises(ValueError, match="event_requires_one_key"):
        q.event(base, _fill(venue="second"), at=21)
    with pytest.raises(ValueError, match="event_requires_one_key"):
        q.event(None, None, at=22)


def test_exact_difference_is_independent_of_decimal_context() -> None:
    with localcontext() as ctx:
        ctx.prec = 6
        issue = BreakQueue().event(
            _fill(fee="99999999999999999999.123456789012345678", fee_asset="USDC"),
            _fill(fee="99999999999999999999.123456789012345679", fee_asset="USDC"),
            at=100,
        )
        assert issue and issue.differences[0].delta == "0.000000000000000001"


@pytest.mark.parametrize("invalid", [1.0, True, "1e5", "00.1", "-0", "NaN", Decimal("Infinity"), Decimal("1e-19"), "0"])
def test_reject_noncanonical_or_nonpositive_fill_amounts(invalid: object) -> None:
    with pytest.raises(ValueError):
        _fill(quantity=invalid)


def test_disallow_incompatible_record_types() -> None:
    for invalid in ({"available": "2"}, {"status": "ACKED"}, {"fee": "1"}, {"price": None}, {"side": None}):
        with pytest.raises(ValueError):
            _fill(**invalid)
    with pytest.raises(ValueError, match="invalid_order"):
        Record.model_validate({**_BASE, "ref": "o1", "kind": "order", "status": "FILLED", "side": "BUY", "filled": "3"})


@pytest.mark.django_db
def test_existing_django_models_normalize_without_inventing_venue_or_account() -> None:
    from trades.models import LedgerBook, Position, Trade

    trade = Trade.objects.create(
        exchange_id="paper",
        trade_id="f1",
        symbol="SOL/USDC",
        quantity=Decimal(2),
        price=Decimal("150.25"),
        notional=Decimal("300.5"),
        quote_currency="USDC",
        side="BUY",
    )
    trade.refresh_from_db()
    assert Record.from_trade(trade, account="book1", order_id="o1") == _fill()
    book = LedgerBook.objects.create(account="book1", method="FIFO")
    pos = Position.objects.create(book=book, asset="SOL", quantity=Decimal(2))
    assert Record.from_position(pos, venue="paper") == Record(
        account="book1", venue="paper", kind="position", ref="SOL", symbol="SOL", quantity=Decimal(2)
    )
