"""Deterministic, side-effect-free order controls and portfolio scenarios in USD."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Context, Decimal, localcontext
from hashlib import sha256
from types import MappingProxyType
from typing import Literal, cast

from pydantic import TypeAdapter

Level = Literal["firm", "desk", "strategy", "trader", "instrument"]
Side = Literal["BUY", "SELL"]
_LEVELS: tuple[Level, ...] = ("firm", "desk", "strategy", "trader", "instrument")
_ZERO = Decimal(0)
_UNIT = Decimal("1e-18")
# Accommodate converted prices, multipliers and commissions before rounding reserves.
_CTX = Context(prec=256, rounding=ROUND_HALF_EVEN)


def _number(value: object, *, signed: bool = False, positive: bool = False, places: int = 36) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("invalid_decimal")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -places or value.adjusted() >= 40:
        raise ValueError("amount_range")
    if (not signed and value < 0) or (positive and not value):
        raise ValueError("invalid_amount")


def _key(value: object) -> None:
    if not isinstance(value, str) or not value or len(value) > 128 or not value.isprintable() or value != value.strip():
        raise ValueError("invalid_identifier")


def _limit(value: int, maximum: int) -> None:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid_limit")


@dataclass(frozen=True)
class Scope:
    firm: str
    desk: str
    strategy: str
    trader: str
    instrument: str

    def __post_init__(self) -> None:
        for name in (self.firm, self.desk, self.strategy, self.trader, self.instrument):
            _key(name)


@dataclass(frozen=True)
class Order:
    scope: Scope
    owner: str
    side: Side
    quantity: Decimal
    price: Decimal
    wash_group: str = ""
    fee_bps: Decimal = _ZERO

    def __post_init__(self) -> None:
        _key(self.owner)
        if self.wash_group != "":
            _key(self.wash_group)
        if self.side not in ("BUY", "SELL"):
            raise ValueError("invalid_side")
        _number(self.quantity, positive=True)
        _number(self.price, positive=True)
        _number(self.fee_bps)
        if self.fee_bps > 10_000:
            raise ValueError("invalid_fee")


@dataclass(frozen=True)
class Holding:
    scope: Scope
    owner: str
    quantity: Decimal
    mark: Decimal

    def __post_init__(self) -> None:
        _key(self.owner)
        _number(self.quantity, signed=True)
        _number(self.mark, positive=True)


def _locates(value: object) -> Mapping[str, Decimal]:
    if not isinstance(value, Mapping):
        raise ValueError("invalid_locate_schedule")
    locates = dict(cast(Mapping[str, Decimal], value))
    for symbol, quantity in locates.items():
        _key(symbol)
        _number(quantity)
    return MappingProxyType(locates)


@dataclass(frozen=True)
class Funds:
    """Budgets after settled positions, before any open-order reservations."""

    buying_power: Decimal
    margin_available: Decimal
    locate_qty: Decimal = _ZERO
    margin_bps: int = 10_000
    locate_by_instrument: Mapping[str, Decimal] | None = field(default=None, hash=False)

    def __post_init__(self) -> None:
        # A settled fee can retain all scales of price * quantity * multiplier * FX * bps / 10000.
        _number(self.buying_power, places=94)
        _number(self.margin_available, places=94)
        _number(self.locate_qty)
        _limit(self.margin_bps, 100_000)
        if self.locate_by_instrument is not None:
            object.__setattr__(self, "locate_by_instrument", _locates(self.locate_by_instrument))

    def locate_for(self, instrument: str) -> Decimal:
        """An explicit schedule replaces the legacy scalar even for unlisted instruments."""
        if self.locate_by_instrument is None:
            return self.locate_qty
        return self.locate_by_instrument.get(instrument, _ZERO)


@dataclass(frozen=True)
class Rule:
    level: Level
    key: str
    max_quantity: Decimal
    max_order_usd: Decimal
    max_gross_usd: Decimal
    max_orders_60s: int
    collar_bps: int

    def __post_init__(self) -> None:
        _key(self.key)
        if self.level not in _LEVELS:
            raise ValueError("invalid_level")
        for amount in (self.max_quantity, self.max_order_usd, self.max_gross_usd):
            _number(amount)
        _limit(self.max_orders_60s, 1_000_000_000)
        _limit(self.collar_bps, 10_000)

    def matches(self, scope: Scope) -> bool:
        return getattr(scope, self.level) == self.key


@dataclass(frozen=True)
class Exposure:
    level: Level
    key: str
    gross_before: Decimal
    gross_after: Decimal
    orders_60s: int


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reasons: tuple[str, ...]
    notional: Decimal
    reserved_cash: Decimal
    reserved_margin: Decimal
    reserved_locate: Decimal
    total_cash: Decimal
    total_margin: Decimal
    total_locate: Decimal
    exposures: tuple[Exposure, ...]


def _check_rules(rules: tuple[Rule, ...]) -> None:
    if len({(r.level, r.key) for r in rules}) != len(rules):
        raise ValueError("duplicate_limit")
    if sum(r.level == "firm" for r in rules) != 1:
        raise ValueError("one_firm_required")


def _reserves(order: Order, margin_bps: int) -> tuple[Decimal, Decimal]:
    gross = order.quantity * order.price
    fee = (gross * order.fee_bps / 10_000).quantize(_UNIT, rounding=ROUND_CEILING)
    cash = gross if order.side == "BUY" else _ZERO
    return (
        cash.quantize(_UNIT, rounding=ROUND_CEILING) + fee,
        (gross * margin_bps / 10_000).quantize(_UNIT, rounding=ROUND_CEILING) + fee,
    )


def _cross(order: Order, old: Order) -> str | None:
    if order.side == old.side or order.scope.instrument != old.scope.instrument:
        return None
    buy, sell = (order, old) if order.side == "BUY" else (old, order)
    if buy.price < sell.price:
        return None
    if order.owner == old.owner:
        return "self_cross"
    if order.wash_group and order.wash_group == old.wash_group:
        return "wash_trade"
    return None


def pretrade(
    order: Order,
    *,
    mark: Decimal,
    funds: Funds,
    rules: tuple[Rule, ...],
    active: Sequence[Order] = (),
    holdings: Sequence[Holding] = (),
    recent: Sequence[Scope] = (),
) -> Decision:
    """Check one order against a complete, consistent snapshot. Do not reserve or execute."""
    _number(mark, positive=True)
    _check_rules(rules)
    with localcontext(_CTX):
        firm = order.scope.firm
        symbol = order.scope.instrument
        open_orders = tuple(o for o in active if o.scope.firm == firm)
        positions = tuple(h for h in holdings if h.scope.firm == firm)
        notional = order.quantity * order.price
        reasons: list[str] = []
        exposures: list[Exposure] = []
        if not any(r.level == "firm" and r.key == firm for r in rules):
            reasons.append("missing_firm_limit")
        for rule in sorted(rules, key=lambda r: _LEVELS.index(r.level)):
            if not rule.matches(order.scope):
                continue
            gross = sum(
                (
                    abs(h.quantity) * (mark if h.scope.instrument == symbol else h.mark)
                    for h in positions
                    if rule.matches(h.scope)
                ),
                _ZERO,
            )
            gross += sum((o.quantity * o.price for o in open_orders if rule.matches(o.scope)), _ZERO)
            count = 1 + sum(s.firm == firm and rule.matches(s) for s in recent)
            exposures.append(Exposure(rule.level, rule.key, gross, gross + notional, count))
            for reason, breached in (
                ("max_quantity", order.quantity > rule.max_quantity),
                ("max_order_usd", notional > rule.max_order_usd),
                ("max_gross_usd", gross + notional > rule.max_gross_usd),
                ("max_orders_60s", count > rule.max_orders_60s),
                ("fat_finger", abs(order.price - mark) * 10_000 > mark * rule.collar_bps),
            ):
                if breached:
                    reasons.append(f"{rule.level}.{reason}")

        cash, margin = _reserves(order, funds.margin_bps)
        total_cash, total_margin = cash, margin
        sells = _ZERO
        for existing in open_orders:
            reason = _cross(order, existing)
            if reason and reason not in reasons:
                reasons.append(reason)
            if existing.owner != order.owner:
                continue
            old_cash, old_margin = _reserves(existing, funds.margin_bps)
            total_cash += old_cash
            total_margin += old_margin
            if existing.scope.instrument == symbol and existing.side == "SELL":
                sells += existing.quantity
        net = sum((h.quantity for h in positions if h.owner == order.owner and h.scope.instrument == symbol), _ZERO)
        inventory = max(_ZERO, net)
        used = max(_ZERO, sells - inventory)
        required = max(_ZERO, sells + (order.quantity if order.side == "SELL" else _ZERO) - inventory)
        if total_cash > funds.buying_power:
            reasons.append("buying_power")
        if total_margin > funds.margin_available:
            reasons.append("margin")
        if required > funds.locate_for(symbol):
            reasons.append("short_locate")
        return Decision(
            not reasons,
            tuple(reasons),
            notional,
            cash,
            margin,
            required - used,
            total_cash,
            total_margin,
            required,
            tuple(exposures),
        )


@dataclass(frozen=True)
class Stress:
    net_before: Decimal
    net_after: Decimal
    gross_after: Decimal
    pnl: Decimal


def _shocked(mark: Decimal, shock: int) -> Decimal:
    if type(shock) is not int or not -10_000 <= shock <= 1_000_000:
        raise ValueError("invalid_shock_bps")
    return mark * (10_000 + shock) / 10_000


def stress(holdings: Sequence[Holding], shocks_bps: Mapping[str, int]) -> Stress:
    """Parallel instrument shocks on linear positions, including shorts."""
    with localcontext(_CTX):
        for symbol, shock in shocks_bps.items():
            _key(symbol)
            _shocked(_ZERO, shock)
        before = after = gross = _ZERO
        for row in holdings:
            before += row.quantity * row.mark
            value = row.quantity * _shocked(row.mark, shocks_bps.get(row.scope.instrument, 0))
            after += value
            gross += abs(value)
        return Stress(before, after, gross, after - before)


@dataclass(frozen=True)
class WhatIf:
    decision: Decision
    current_stress: Stress
    incremental_pnl: Decimal
    projected_pnl: Decimal


def what_if(
    order: Order,
    *,
    mark: Decimal,
    funds: Funds,
    rules: tuple[Rule, ...],
    shocks_bps: Mapping[str, int],
    active: Sequence[Order] = (),
    holdings: Sequence[Holding] = (),
    recent: Sequence[Scope] = (),
) -> WhatIf:
    """Model a single fill at the submitted price, even for a denied order. No state changes."""
    decision = pretrade(order, mark=mark, funds=funds, rules=rules, active=active, holdings=holdings, recent=recent)
    positions = tuple(
        replace(h, mark=mark) if h.scope.instrument == order.scope.instrument else h
        for h in holdings
        if h.scope.firm == order.scope.firm
    )
    current = stress(positions, shocks_bps)
    with localcontext(_CTX):
        projected_mark = _shocked(mark, shocks_bps.get(order.scope.instrument, 0))
        signed = order.quantity if order.side == "BUY" else -order.quantity
        incremental = signed * (projected_mark - order.price) - decision.notional * order.fee_bps / 10_000
        return WhatIf(decision, current, incremental, current.pnl + incremental)


def historical_var(pnl_usd: Sequence[Decimal], confidence_bps: int = 9500) -> Decimal:
    """Nearest-rank historical loss quantile for equally spaced P&L observations."""
    _limit(confidence_bps, 10_000)
    if not pnl_usd or not confidence_bps:
        raise ValueError("missing_history_or_confidence")
    with localcontext(_CTX):
        for pnl in pnl_usd:
            _number(pnl, signed=True)
        rank = (confidence_bps * len(pnl_usd) + 9999) // 10_000
        return max(_ZERO, -sorted(pnl_usd, reverse=True)[rank - 1])


@dataclass(frozen=True)
class Drawdown:
    max_usd: Decimal
    max_bps: Decimal


def drawdown(equity_usd: Sequence[Decimal]) -> Drawdown:
    """Maximum absolute and relative peak-to-trough declines, which may occur at different times."""
    if not equity_usd:
        raise ValueError("missing_equity")
    peak = equity_usd[0]
    _number(peak, positive=True)
    with localcontext(_CTX):
        worst = ratio = _ZERO
        for equity in equity_usd:
            _number(equity, signed=True)
            peak = max(peak, equity)
            loss = peak - equity
            worst = max(worst, loss)
            ratio = max(ratio, loss * 10_000 / peak)
        return Drawdown(worst, ratio.quantize(_UNIT))


@dataclass(frozen=True)
class Change:
    version: int
    action: Literal["propose", "approve", "reject"]
    actor: str
    reason: str
    at_s: int
    previous: str
    rules: tuple[Rule, ...] = ()

    @property
    def digest(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), default=str)
        return sha256(payload.encode()).hexdigest()


_JOURNAL = TypeAdapter(tuple[Change, ...])


@dataclass(frozen=True)
class LimitBook:
    """Pure four-eyes workflow. The caller authenticates actors and persists the journal and trusted head."""

    makers: frozenset[str]
    checkers: frozenset[str]
    history: tuple[Change, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.makers) is not frozenset
            or type(self.checkers) is not frozenset
            or type(self.history) is not tuple
        ):
            raise ValueError("immutable_limit_book_required")
        if not self.makers or not self.checkers or self.makers & self.checkers:
            raise ValueError("roles_must_be_disjoint")
        for actor in self.makers | self.checkers:
            _key(actor)
        head, version, timestamp, pending = "", 0, 0, False
        for row in self.history:
            _key(row.reason)
            if type(row.rules) is not tuple:
                raise ValueError("immutable_rules_required")
            if type(row.at_s) is not int or row.at_s < timestamp or row.previous != head:
                raise ValueError("invalid_change_history")
            if row.action == "propose":
                if row.actor not in self.makers or pending:
                    raise ValueError("invalid_proposer_or_pending_change")
                _check_rules(row.rules)
                pending = True
                version += 1
            elif row.action in ("approve", "reject"):
                if row.actor not in self.checkers or not pending or row.rules:
                    raise ValueError("invalid_reviewer_or_pending_change")
                pending = False
            else:
                raise ValueError("invalid_change_action")
            if type(row.version) is not int or row.version != version:
                raise ValueError("invalid_change_version")
            head, timestamp = row.digest, row.at_s

    @property
    def head(self) -> str:
        return self.history[-1].digest if self.history else ""

    @property
    def active(self) -> Change:
        """The latest approved proposal. Pending and rejected changes never replace it."""
        for index in range(len(self.history) - 1, 0, -1):
            if self.history[index].action == "approve":
                return self.history[index - 1]
        raise ValueError("no_approved_limits")

    def propose(self, actor: str, rules: tuple[Rule, ...], *, reason: str, at_s: int) -> "LimitBook":
        version = self.history[-1].version + 1 if self.history else 1
        row = Change(version, "propose", actor, reason, at_s, self.head, tuple(rules))
        return replace(self, history=(*self.history, row))

    def review(self, actor: str, proposal: str, *, approve: bool, reason: str, at_s: int) -> "LimitBook":
        if not self.history or self.head != proposal or type(approve) is not bool:
            raise ValueError("stale_proposal")
        row = Change(self.history[-1].version, "approve" if approve else "reject", actor, reason, at_s, proposal)
        return replace(self, history=(*self.history, row))

    def dump(self) -> bytes:
        return _JOURNAL.dump_json(self.history)

    @classmethod
    def restore(
        cls, makers: frozenset[str], checkers: frozenset[str], data: bytes, *, expected_head: str
    ) -> "LimitBook":
        book = cls(makers, checkers, _JOURNAL.validate_json(data, strict=True))
        if book.head != expected_head or book.dump() != data:
            raise ValueError("untrusted_limit_history")
        return book
