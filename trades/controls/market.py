"""Local instrument reference data and exact-price guards for simulated orders."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Context, Decimal, Inexact, localcontext
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VenueState = Literal["open", "halted", "closed", "maintenance"]
Source = Literal["mark", "index", "last"]

_BPS = Decimal("10000")
_DEFAULT_COLLAR = Decimal("100")
_DEFAULT_AGE = timedelta(seconds=30)
# Four numeric(38,18) factors fit in 152 significant digits. Division by
# 10,000 only shifts the exponent. Do not inherit the caller's rounding limits.
_EXACT = Context(prec=160)
_EXACT.traps[Inexact] = True


def _identifier(value: object, *, canonical: bool = False) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or not value.isascii():
        raise ValueError("invalid_instrument_id")
    if not value[0].isalnum() or not value[-1].isalnum() or any(not (c.isalnum() or c in "._-:/") for c in value):
        raise ValueError("invalid_instrument_id")
    if canonical and value != value.upper():
        raise ValueError("invalid_canonical_symbol")


def _amount(value: object, name: str, *, bps: bool = False, rebate: bool = False) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"invalid_{name}")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -18 or value.adjusted() >= 20:
        raise ValueError(f"invalid_{name}")
    if bps:
        if value.copy_abs() > _BPS or (value.is_signed() and (not rebate or value.is_zero())):
            raise ValueError(f"invalid_{name}")
    elif value <= 0:
        raise ValueError(f"invalid_{name}")


def _utc(at: object) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("aware_datetime_required")
    try:
        result = at.astimezone(UTC)
        # Attaching ZoneInfo to a nonexistent local time can silently move it
        # across the spring DST gap. Require an actual instant on that clock.
        if result.astimezone(at.tzinfo).replace(tzinfo=None) != at.replace(tzinfo=None):
            raise ValueError("nonexistent_local_time")
        return result
    except OverflowError:
        raise ValueError("invalid_datetime") from None


@dataclass(frozen=True, slots=True)
class TradingCalendar:
    """Weekly local session, with optional overnight trading and closed dates."""

    timezone: str = "UTC"
    weekdays: frozenset[int] = frozenset(range(7))
    opens_at: time = time.min
    closes_at: time | None = None
    holidays: frozenset[date] = frozenset()

    def __post_init__(self) -> None:
        self._zone()
        if (
            type(self.weekdays) is not frozenset
            or not self.weekdays
            or any(type(day) is not int or not 0 <= day < 7 for day in self.weekdays)
        ):
            raise ValueError("invalid_weekdays")
        if type(self.holidays) is not frozenset or any(type(day) is not date for day in self.holidays):
            raise ValueError("invalid_holidays")
        for clock in (self.opens_at, self.closes_at):
            if clock is not None and (type(clock) is not time or clock.tzinfo is not None):
                raise ValueError("invalid_session")
        if type(self.opens_at) is not time or self.opens_at == self.closes_at:
            raise ValueError("invalid_session")

    def _zone(self) -> tzinfo:
        if type(self.timezone) is not str or not self.timezone:
            raise ValueError("invalid_timezone")
        try:
            return UTC if self.timezone == "UTC" else ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("invalid_timezone") from None

    def is_open(self, at: datetime) -> bool:
        try:
            local = _utc(at).astimezone(self._zone())
            session, clock = local.date(), local.time()
            if session in self.holidays:
                return False
            if self.closes_at is None:
                if clock < self.opens_at:
                    return False
            elif self.opens_at < self.closes_at:
                if not self.opens_at <= clock < self.closes_at:
                    return False
            elif clock < self.closes_at:
                session -= timedelta(days=1)
            elif clock < self.opens_at:
                return False
            return session.weekday() in self.weekdays and session not in self.holidays
        except OverflowError:
            raise ValueError("invalid_datetime") from None


@dataclass(frozen=True, slots=True)
class Instrument:
    """A linear contract on one venue. Monetary values use the quote currency."""

    venue: str
    symbol: str
    venue_symbol: str
    tick_size: Decimal
    lot_size: Decimal
    multiplier: Decimal = Decimal("1")
    taker_fee_bps: Decimal = Decimal("0")
    maker_fee_bps: Decimal = Decimal("0")
    calendar: TradingCalendar = TradingCalendar()
    venue_state: VenueState = "open"

    def __post_init__(self) -> None:
        _identifier(self.venue)
        _identifier(self.symbol, canonical=True)
        _identifier(self.venue_symbol)
        _amount(self.tick_size, "tick_size")
        _amount(self.lot_size, "lot_size")
        _amount(self.multiplier, "multiplier")
        _amount(self.taker_fee_bps, "taker_fee_bps", bps=True)
        _amount(self.maker_fee_bps, "maker_fee_bps", bps=True, rebate=True)
        if type(self.calendar) is not TradingCalendar:
            raise ValueError("invalid_calendar")
        if self.venue_state not in ("open", "halted", "closed", "maintenance"):
            raise ValueError("invalid_venue_state")

    def _price(self, price: Decimal) -> None:
        _amount(price, "price")
        with localcontext(_EXACT):
            if price % self.tick_size:
                raise ValueError("off_tick")

    def validate_limit(self, price: Decimal, at: datetime) -> None:
        if self.venue_state != "open":
            raise ValueError("venue_unavailable")
        if not self.calendar.is_open(at):
            raise ValueError("market_closed")
        self._price(price)

    def _quantity(self, quantity: Decimal) -> None:
        _amount(quantity, "quantity")
        with localcontext(_EXACT):
            if quantity % self.lot_size:
                raise ValueError("off_lot")

    def validate_order(self, price: Decimal, quantity: Decimal, at: datetime) -> None:
        """Validate the static contract and session. valid_price adds the live collar."""
        self.validate_limit(price, at)
        self._quantity(quantity)

    def notional(self, price: Decimal, quantity: Decimal) -> Decimal:
        """Gross quote amount for a grid-aligned price and contract count."""
        self._price(price)
        self._quantity(quantity)
        with localcontext(_EXACT):
            return price * quantity * self.multiplier

    def fee(self, price: Decimal, quantity: Decimal, *, maker: bool = False) -> Decimal:
        if type(maker) is not bool:
            raise ValueError("invalid_liquidity_role")
        rate = self.maker_fee_bps if maker else self.taker_fee_bps
        with localcontext(_EXACT):
            return self.notional(price, quantity) * rate / _BPS


class ReferenceData:
    """Resolve venue-specific identifiers exactly, with no implicit venue fallback."""

    def __init__(self, instruments: Iterable[Instrument]) -> None:
        self._local: dict[tuple[str, str], Instrument] = {}
        self._canonical: dict[tuple[str, str], Instrument] = {}
        states: dict[str, VenueState] = {}
        for instrument in instruments:
            if type(instrument) is not Instrument:
                raise ValueError("invalid_instrument")
            venue = instrument.venue
            if states.setdefault(venue, instrument.venue_state) != instrument.venue_state:
                raise ValueError("conflicting_venue_state")
            local = (venue, instrument.venue_symbol)
            canonical = (venue, instrument.symbol)
            if local in self._local or canonical in self._canonical:
                raise ValueError("ambiguous_instrument")
            self._local[local] = self._canonical[canonical] = instrument

    def resolve(self, venue: str, venue_symbol: str) -> Instrument:
        _identifier(venue)
        _identifier(venue_symbol)
        try:
            return self._local[venue, venue_symbol]
        except KeyError:
            raise ValueError("unknown_instrument") from None

    def canonical(self, venue: str, symbol: str) -> Instrument:
        _identifier(venue)
        _identifier(symbol, canonical=True)
        try:
            return self._canonical[venue, symbol]
        except KeyError:
            raise ValueError("unknown_instrument") from None


@dataclass(frozen=True, slots=True)
class Quote:
    price: Decimal
    at: datetime

    def __post_init__(self) -> None:
        _amount(self.price, "quote")
        object.__setattr__(self, "at", _utc(self.at))


@dataclass(frozen=True, slots=True)
class SelectedPrice:
    price: Decimal
    source: Source
    at: datetime
    age: timedelta

    @property
    def fallback(self) -> bool:
        return self.source != "mark"


@dataclass(frozen=True, slots=True)
class MarketData:
    """A per-venue snapshot with an independent observation time per source."""

    venue: str
    symbol: str
    mark: Quote | None = None
    index: Quote | None = None
    last: Quote | None = None

    def __post_init__(self) -> None:
        _identifier(self.venue)
        _identifier(self.symbol, canonical=True)
        if any(q is not None and type(q) is not Quote for q in (self.mark, self.index, self.last)):
            raise ValueError("invalid_quote")

    def select(self, at: datetime, *, max_age: timedelta = _DEFAULT_AGE, fallback: bool = True) -> SelectedPrice:
        """Prefer mark, then index, then last. Ignore absent or stale observations only."""
        if type(max_age) is not timedelta or max_age < timedelta(0):
            raise ValueError("invalid_max_age")
        if type(fallback) is not bool:
            raise ValueError("invalid_fallback")
        now = _utc(at)
        sources: tuple[tuple[Source, Quote | None], ...] = (
            ("mark", self.mark),
            ("index", self.index),
            ("last", self.last),
        )
        observed = False
        for source, quote in sources:
            if quote is None or (not fallback and source != "mark"):
                continue
            observed = True
            age = now - quote.at
            if age < timedelta(0):
                raise ValueError("future_quote")
            if age <= max_age:
                return SelectedPrice(quote.price, source, quote.at, age)
        raise ValueError("stale_market_data" if observed else "missing_market_data")


def valid_price(
    instrument: Instrument,
    price: Decimal,
    market: MarketData,
    at: datetime,
    *,
    max_age: timedelta = _DEFAULT_AGE,
    collar_bps: Decimal = _DEFAULT_COLLAR,
    fallback: bool = True,
) -> SelectedPrice:
    """Check venue, session, tick and symmetric collar. Return the reference used."""
    if type(instrument) is not Instrument or type(market) is not MarketData:
        raise ValueError("invalid_market_data")
    if (instrument.venue, instrument.symbol) != (market.venue, market.symbol):
        raise ValueError("market_mismatch")
    instrument.validate_limit(price, at)
    _amount(collar_bps, "collar_bps", bps=True)
    reference = market.select(at, max_age=max_age, fallback=fallback)
    with localcontext(_EXACT):
        if abs(price - reference.price) * _BPS > reference.price * collar_bps:
            raise ValueError("price_outside_collar")
    return reference
