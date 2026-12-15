"""Examples and conservation properties for pure long-only lot arithmetic."""

from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trades.domain.lots import Lot, Method, acquire, consume, value

_FIRST = Lot("first", Decimal(3), Decimal(30))
_SECOND = Lot("second", Decimal(2), Decimal(40))
_METHODS: tuple[Method, ...] = ("FIFO", "LIFO", "AVERAGE")
_UNIT = Decimal("1e-18")
_MAX = Decimal("99999999999999999999.999999999999999999")


@pytest.mark.parametrize(
    ("method", "released", "remaining", "pnl"),
    [
        ("FIFO", "30", Lot("second", Decimal(2), Decimal(40)), "-10"),
        ("LIFO", "50", Lot("first", Decimal(2), Decimal(20)), "10"),
        ("AVERAGE", "42", Lot("first", Decimal(2), Decimal(28)), "2"),
    ],
)
def test_methods(method: Method, released: str, remaining: Lot, pnl: str) -> None:
    source = acquire((), _FIRST, method)
    held = acquire(source, _SECOND, method)
    assert len(held) == (1 if method == "AVERAGE" else 2)
    expected = ((remaining,), Decimal(released))
    assert consume(held, Decimal(3), method) == expected
    assert consume((_FIRST, _SECOND), Decimal(3), method) == expected
    assert value((remaining,), Decimal(15)) == Decimal(pnl)
    assert source == (_FIRST,)


def test_chronology_and_exact_residual() -> None:
    lots = (Lot("thirds", Decimal(3), Decimal(1)), _SECOND)
    first, a = consume(lots, Decimal(1), "FIFO")
    second, b = consume(first, Decimal(1), "FIFO")
    third, c = consume(second, Decimal(1), "FIFO")
    assert (a, b, c) == (Decimal("0.333333333333333333"), Decimal("0.333333333333333334"), a)
    assert third == (_SECOND,)
    assert consume(lots, Decimal(1), "LIFO")[0] == (lots[0], Lot("second", Decimal(1), Decimal(20)))


@pytest.mark.parametrize(("cost", "portion"), [(1, 0), (3, 2), (5, 2)])
def test_half_even_and_last_lot(cost: int, portion: int) -> None:
    held = (Lot("tiny", Decimal(2), _UNIT * cost),)
    after, first = consume(held, Decimal(1), "FIFO")
    assert first == portion * _UNIT
    assert consume(after, Decimal(1), "FIFO") == ((), (cost - portion) * _UNIT)


def test_caller_precision_and_traps_are_unchanged() -> None:
    with localcontext() as ctx:
        ctx.prec = 4
        ctx.rounding = ROUND_UP
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        held = acquire((), Lot("maximum", _MAX, _MAX), "AVERAGE")
        rest, removed = consume(held, _UNIT, "AVERAGE")
        assert removed == _UNIT
        assert rest[0].cost == Decimal("99999999999999999999.999999999999999998")
        assert value(held, _MAX) == Decimal("9999999999999999999899999999999999999800.000000000000000001")
        assert consume((Lot("thirds", Decimal(3), Decimal(1)),), Decimal(1), "LIFO")[1] == Decimal(
            "0.333333333333333333"
        )
        assert ctx.prec == 4 and ctx.rounding == ROUND_UP and ctx.traps[Inexact]


def test_value_uses_one_mark_for_the_entire_position() -> None:
    tiny = Lot("tiny", _UNIT, Decimal(0))
    assert value((), Decimal("2")) == 0
    assert value((tiny,), Decimal("0.5")) == 0
    assert value((tiny, tiny), Decimal("0.5")) == _UNIT
    assert value((_FIRST,), Decimal(0)) == Decimal(-30)


@pytest.mark.parametrize("invalid", ["NaN", "sNaN", "Infinity", "-Infinity", "-1", "1E20", "0.0000000000000000001"])
def test_invalid_numbers(invalid: str) -> None:
    bad = Decimal(invalid)
    with pytest.raises(ValueError, match="invalid_quantity"):
        Lot("bad", bad, Decimal(1))
    with pytest.raises(ValueError, match="invalid_quantity"):
        consume((_FIRST,), bad, "FIFO")
    with pytest.raises(ValueError, match="invalid_cost"):
        Lot("bad", Decimal(1), bad)
    with pytest.raises(ValueError, match="invalid_mark_usd"):
        value((_FIRST,), bad)


def test_input_and_overdraft_errors() -> None:
    with pytest.raises(ValueError, match="invalid_origin"):
        Lot(" ", Decimal(1), Decimal(1))
    with pytest.raises(ValueError, match="invalid_quantity"):
        Lot("empty", Decimal(0), Decimal(1))
    with pytest.raises(ValueError, match="invalid_cost"):
        Lot("wrong type", Decimal(1), cast(Decimal, "1.5"))
    with pytest.raises(ValueError, match="invalid_lot"):
        consume((cast(Lot, None),), Decimal(1), "FIFO")
    with pytest.raises(ValueError, match="invalid_method"):
        acquire((), _FIRST, cast(Method, "OTHER"))
    with pytest.raises(ValueError, match="invalid_method"):
        consume((_FIRST,), Decimal(1), cast(Method, "OTHER"))
    with pytest.raises(ValueError, match="invalid_quantity"):
        consume((_FIRST,), Decimal(0), "LIFO")
    with pytest.raises(ValueError, match="insufficient_quantity"):
        consume((), Decimal(1), "AVERAGE")
    with pytest.raises(ValueError, match="insufficient_quantity"):
        consume((_FIRST,), Decimal("3.000000000000000001"), "LIFO")


@pytest.mark.parametrize("method", _METHODS)
def test_position_overflow(method: Method) -> None:
    with pytest.raises(ValueError, match="invalid_quantity"):
        acquire((_FIRST,), Lot("more", _MAX, _UNIT), method)
    with pytest.raises(ValueError, match="invalid_cost"):
        acquire((_FIRST,), Lot("more", _UNIT, _MAX), method)


@given(
    method=st.sampled_from(_METHODS),
    entries=st.lists(st.tuples(st.integers(1, 1000), st.integers(0, 10**21)), min_size=1, max_size=9),
    splits=st.lists(st.integers(1, 1000), min_size=1, max_size=8),
)
def test_repeated_disposals_conserve_quantity_and_cost(
    method: Method, entries: list[tuple[int, int]], splits: list[int]
) -> None:
    lots: tuple[Lot, ...] = ()
    for i, (qty, cost) in enumerate(entries):
        lots = acquire(lots, Lot(str(i), qty * _UNIT, cost * _UNIT), method)
    remaining = sum(q for q, _ in entries)
    basis = sum(c for _, c in entries) * _UNIT
    for take in [*splits, remaining]:
        used = min(take, remaining)
        lots, removed = consume(lots, used * _UNIT, method)
        remaining -= used
        basis -= removed
        assert removed >= 0
        assert sum(lot.quantity for lot in lots) == remaining * _UNIT
        assert sum(lot.cost for lot in lots) == basis
        if not remaining:
            break
    assert lots == () and basis == 0
