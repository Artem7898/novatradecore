"""Offline checks for instrument identity, session gates and exact price protection."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from trades.controls.market import Instrument, MarketData, Quote, ReferenceData, TradingCalendar, valid_price

D = Decimal
NOW = datetime(2026, 7, 6, 14, 0, tzinfo=UTC)
INSTRUMENT = Instrument("spot-a", "SOL/USDC", "SOLUSDC", D("0.05"), D("0.01"))
MARKET = MarketData("spot-a", "SOL/USDC", mark=Quote(D("100"), NOW))


def test_exact_mapping_and_reverse_lookup_by_venue() -> None:
    other = replace(INSTRUMENT, venue="spot-b", venue_symbol="sol_usdc", tick_size=D("1"))
    refs = ReferenceData(iter((INSTRUMENT, other)))
    assert refs.resolve("spot-a", "SOLUSDC") is INSTRUMENT
    assert refs.resolve("spot-b", "sol_usdc") is other
    assert refs.canonical("spot-b", "SOL/USDC") is other
    with pytest.raises(ValueError, match="unknown_instrument"):
        refs.resolve("spot-b", "SOLUSDC")
    with pytest.raises(ValueError, match="unknown_instrument"):
        refs.canonical("spot-a", "ETH/USDC")


@pytest.mark.parametrize(
    "other",
    [
        INSTRUMENT,
        replace(INSTRUMENT, venue_symbol="SOL-USDC"),
        replace(INSTRUMENT, symbol="ETH/USD"),
    ],
)
def test_duplicate_mapping_is_rejected(other: Instrument) -> None:
    with pytest.raises(ValueError, match="ambiguous_instrument"):
        ReferenceData([INSTRUMENT, other])


def test_same_venue_cannot_be_open_and_halted_in_one_snapshot() -> None:
    halted = replace(INSTRUMENT, symbol="ETH/USD", venue_symbol="ETHUSD", venue_state="halted")
    with pytest.raises(ValueError, match="conflicting_venue_state"):
        ReferenceData([INSTRUMENT, halted])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("venue", ""),
        ("venue", "a\n"),
        ("venue_symbol", " SOLUSDC"),
        ("symbol", "sol/USDC"),
        ("symbol", "A" * 65),
        ("venue_state", "unexpected"),
        ("calendar", None),
        ("tick_size", 0.01),
        ("lot_size", D(0)),
        ("multiplier", D("-0.1")),
        ("taker_fee_bps", D("-1")),
        ("maker_fee_bps", D("-10001")),
        ("maker_fee_bps", D("NaN")),
    ],
)
def test_bad_reference_data(field: str, value: Any) -> None:
    with pytest.raises(ValueError):
        replace(INSTRUMENT, **{field: value})


@pytest.mark.parametrize(
    "value", [D("NaN"), D("sNaN"), D("Infinity"), D("-0"), D("-1"), D("1E-19"), D("1E20"), 1, 1.5, True, "1"]
)
def test_reject_invalid_money_without_coercion(value: Any) -> None:
    with pytest.raises(ValueError, match="invalid_quote"):
        Quote(value, NOW)
    with pytest.raises(ValueError, match="invalid_price"):
        INSTRUMENT.validate_order(value, D(1), NOW)
    with pytest.raises(ValueError, match="invalid_quantity"):
        INSTRUMENT.validate_order(D(100), value, NOW)


def test_grid_not_decimal_places_and_linear_contract_fees() -> None:
    contract = replace(INSTRUMENT, multiplier=D("10"), taker_fee_bps=D("2.5"), maker_fee_bps=D("-1"))
    contract.validate_order(D("100.050"), D("0.03"), NOW)
    assert contract.notional(D("100.050"), D("0.03")) == D("30.015")
    assert contract.fee(D("100.050"), D("0.03")) == D("0.00750375")
    assert contract.fee(D("100.050"), D("0.03"), maker=True) == D("-0.0030015")
    with pytest.raises(ValueError, match="off_tick"):
        contract.validate_order(D("100.04"), D("0.03"), NOW)
    with pytest.raises(ValueError, match="off_lot"):
        contract.validate_order(D("100"), D("0.011"), NOW)


def test_exact_arithmetic_does_not_inherit_callers_decimal_context() -> None:
    quantum = D("1E-18")
    maximum = D("99999999999999999999.999999999999999999")
    rate = D("9999.999999999999999999")
    contract = replace(INSTRUMENT, tick_size=quantum, lot_size=quantum, multiplier=maximum, taker_fee_bps=rate)
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.Emax = 4
        ctx.Emin = -4
        ctx.traps[Inexact] = True
        assert Fraction(contract.notional(maximum, maximum)) == Fraction(maximum) ** 3
        assert Fraction(contract.fee(maximum, maximum)) == Fraction(maximum) ** 3 * Fraction(rate) / 10000
        assert (
            Fraction(contract.fee(quantum, quantum))
            == Fraction(quantum) ** 2 * Fraction(maximum) * Fraction(rate) / 10000
        )
        valid_price(contract, D("101"), MARKET, NOW)
        with pytest.raises(ValueError, match="price_outside_collar"):
            valid_price(contract, D("101.000000000000000001"), MARKET, NOW)
        assert ctx.prec == 3 and ctx.Emax == 4


@pytest.mark.parametrize("state", ["closed", "maintenance", "halted"])
def test_state_blocks_new_orders_and_price_checks(state: Any) -> None:
    contract = replace(INSTRUMENT, venue_state=state)
    with pytest.raises(ValueError, match="venue_unavailable"):
        contract.validate_order(D("100"), D(1), NOW)
    with pytest.raises(ValueError, match="venue_unavailable"):
        valid_price(contract, D("100"), MARKET, NOW)


def test_venue_local_weekdays_dst_holidays_and_exclusive_close() -> None:
    calendar = TradingCalendar(
        "America/New_York", frozenset(range(5)), time(9, 30), time(16), frozenset({date(2026, 7, 7)})
    )
    contract = replace(INSTRUMENT, calendar=calendar)
    assert not calendar.is_open(datetime(2026, 1, 5, 14, 29, tzinfo=UTC))
    assert calendar.is_open(datetime(2026, 1, 5, 14, 30, tzinfo=UTC))
    assert calendar.is_open(datetime(2026, 7, 6, 13, 30, tzinfo=UTC))
    assert not calendar.is_open(datetime(2026, 7, 6, 20, tzinfo=UTC))
    assert not calendar.is_open(NOW - timedelta(days=1))
    with pytest.raises(ValueError, match="market_closed"):
        contract.validate_order(D("100"), D("1"), NOW + timedelta(days=1))


def test_overnight_session_belongs_to_the_opening_weekday() -> None:
    session = TradingCalendar(weekdays=frozenset({0}), opens_at=time(22), closes_at=time(2))
    tail = NOW + timedelta(hours=11)
    assert not session.is_open(NOW)
    assert session.is_open(NOW.replace(hour=22))
    assert session.is_open(tail)
    assert not session.is_open(tail + timedelta(hours=1))
    assert not replace(session, holidays=frozenset({tail.date()})).is_open(tail)
    assert not replace(session, holidays=frozenset({NOW.date()})).is_open(tail)
    assert not TradingCalendar(opens_at=time(15)).is_open(NOW)


@pytest.mark.parametrize(
    "fields",
    [
        {"timezone": "No/Such_Zone"},
        {"opens_at": time(9), "closes_at": time(9)},
        {"opens_at": time(9, tzinfo=UTC)},
        {"opens_at": None},
        {"weekdays": frozenset({7})},
        {"weekdays": frozenset[int]()},
        {"holidays": frozenset({NOW})},
    ],
)
def test_misconfigured_calendar(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        TradingCalendar(**fields)


def test_naive_and_nonexistent_local_times_rejected() -> None:
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValueError, match="aware_datetime_required"):
        INSTRUMENT.validate_order(D(1), D(1), naive)
    with pytest.raises(ValueError, match="aware_datetime_required"):
        Quote(D(1), naive)
    gap = datetime(2026, 3, 8, 2, 30, tzinfo=ZoneInfo("America/New_York"))
    with pytest.raises(ValueError, match="nonexistent_local_time"):
        MARKET.select(gap)


def test_equal_wall_times_across_autumn_dst_are_an_hour_apart() -> None:
    local = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    book = replace(MARKET, mark=Quote(D(100), local))
    with pytest.raises(ValueError, match="stale_market_data"):
        book.select(local.replace(fold=1))
    quote = book.select(local.replace(fold=1), max_age=timedelta(hours=1))
    assert quote.at.tzinfo is UTC and quote.age == timedelta(hours=1)


def test_prefer_mark_then_index_then_last_with_independent_freshness() -> None:
    old = NOW - timedelta(seconds=30)
    book = replace(MARKET, mark=Quote(D(100), old), index=Quote(D(99), NOW), last=Quote(D(98), NOW))
    ref = book.select(NOW)
    assert (ref.price, ref.source, ref.fallback, ref.age) == (D(100), "mark", False, timedelta(seconds=30))
    later = NOW + timedelta(microseconds=1)
    index = valid_price(INSTRUMENT, D(99), book, later)
    assert index.fallback and index.source == "index" and index.price == D(99)
    assert replace(book, index=None).select(later).source == "last"
    with pytest.raises(ValueError, match="stale_market_data"):
        valid_price(INSTRUMENT, D(100), book, later, fallback=False)
    with pytest.raises(ValueError, match="stale_market_data"):
        book.select(later + timedelta(seconds=30))
    with pytest.raises(ValueError, match="missing_market_data"):
        replace(book, mark=None).select(NOW, fallback=False)
    with pytest.raises(ValueError, match="missing_market_data"):
        MarketData("spot-a", "SOL/USDC").select(NOW)


def test_future_mark_or_invalid_age_cannot_force_a_fallback() -> None:
    with pytest.raises(ValueError, match="future_quote"):
        replace(MARKET, mark=Quote(D(100), NOW + timedelta(microseconds=1)), index=Quote(D(100), NOW)).select(NOW)
    with pytest.raises(ValueError, match="invalid_max_age"):
        MARKET.select(NOW, max_age=timedelta(seconds=-1))
    assert MARKET.select(NOW, max_age=timedelta(0)).age == timedelta(0)


def test_collar_inclusive_on_both_sides_and_no_price_shopping() -> None:
    book = replace(MARKET, index=Quote(D("101.05"), NOW))
    for price in (D("99"), D("101")):
        assert valid_price(INSTRUMENT, price, book, NOW).price == D(100)
    for price in (D("98.95"), D("101.05")):
        with pytest.raises(ValueError, match="price_outside_collar"):
            valid_price(INSTRUMENT, price, book, NOW)
    with pytest.raises(ValueError, match="off_tick"):
        valid_price(INSTRUMENT, D("100.01"), book, NOW)
    with pytest.raises(ValueError, match="price_outside_collar"):
        valid_price(INSTRUMENT, D("100.05"), book, NOW, collar_bps=D("0"))
    with pytest.raises(ValueError, match="invalid_collar_bps"):
        valid_price(INSTRUMENT, D("100"), book, NOW, collar_bps=D("-1"))


@pytest.mark.parametrize("other", [replace(MARKET, venue="spot-b"), replace(MARKET, symbol="SOL/USD")])
def test_prices_must_match_canonical_symbol_and_venue(other: MarketData) -> None:
    with pytest.raises(ValueError, match="market_mismatch"):
        valid_price(INSTRUMENT, D("100"), other, NOW)
