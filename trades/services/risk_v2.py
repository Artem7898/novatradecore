"""Shadow-only evaluation over observed fills. No order execution or persistence."""

import hashlib
import json
import re
from collections import Counter, deque
from decimal import Decimal, localcontext
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, model_validator

from trades.schemas.requests import TradeSchemaIn


def _positive(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,18})?", value):
        raise ValueError("expected_decimal_string")
    number = Decimal(value)
    if not number:
        raise ValueError("expected_positive_amount")
    return number


_Money = Annotated[
    Decimal,
    BeforeValidator(_positive),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]
_Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
_Seconds = Annotated[int, Field(ge=0, lt=253402300800)]
_Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
_Version = Annotated[str, Field(pattern=r"^risk-v2\.[0-9]{1,4}\.[0-9]{1,4}$")]
_Bps = Annotated[int, Field(gt=0, le=10000)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Limits(_Strict):
    version: _Version
    kill_switch: bool
    max_quantity: _Money
    max_notional_usd: _Money
    review_notional_usd: _Money
    max_exposure_usd: _Money
    max_concentration_bps: _Bps
    max_trades_60s: int = Field(gt=0)
    max_daily_trades: int = Field(gt=0)
    max_daily_notional_usd: _Money
    max_daily_loss_usd: _Money
    max_drawdown_bps: _Bps
    max_depeg_bps: _Bps
    max_fx_age_s: int = Field(ge=0)

    @model_validator(mode="after")
    def review_range(self) -> Self:
        if self.review_notional_usd > self.max_notional_usd:
            raise ValueError("unreachable_review")
        return self

    @property
    def digest(self) -> str:
        return _hash(self.model_dump(mode="json"))


class Revision(_Strict):
    version: _Version
    sha256: _Digest
    previous_sha256: _Digest | None
    changed_at_s: _Seconds
    author: _Name
    reason: str = Field(min_length=1, max_length=512)
    status: Literal["shadow"]


def check_history(limits: Limits, history: list[Revision]) -> None:
    previous = None
    changed = -1
    seen: set[str] = set()
    for row in history:
        if row.previous_sha256 != previous or row.version in seen or row.changed_at_s < changed:
            raise ValueError("invalid_policy_history")
        seen.add(row.version)
        previous = row.sha256
        changed = row.changed_at_s
    if not any(row.version == limits.version and row.sha256 == limits.digest for row in history):
        raise ValueError("unregistered_policy")


class ExecutionContext(_Strict):
    timestamp_s: _Seconds
    equity_before_usd: _Money
    equity_after_usd: _Money
    fx_usd: _Money
    fx_timestamp_s: _Seconds
    fx_source: _Name


class Observation(ExecutionContext):
    account: _Name
    trade: TradeSchemaIn
    fill_price: _Money
    fill_quantity: _Money

    @model_validator(mode="after")
    def validate_fx(self) -> Self:
        if self.fx_timestamp_s > self.timestamp_s or (self.trade.quote_currency == "USD" and self.fx_usd != 1):
            raise ValueError("invalid_fx")
        return self


class Review(_Strict):
    decision_sha256: _Digest
    action: Literal["approve", "decline"]
    reviewer: _Name
    ticket: _Name
    reviewed_at_s: _Seconds


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ShadowBook(BaseModel):
    """One account's rolling state. Serialize with mode=json to retain decimal precision."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    units: dict[str, Decimal] = Field(default_factory=dict[str, Decimal])
    exposure: dict[str, Decimal] = Field(default_factory=dict[str, Decimal])
    gross: Decimal = Decimal(0)
    peak: Decimal = Decimal(0)
    opening: Decimal = Decimal(0)
    volume: Decimal = Decimal(0)
    day: int = -1
    count: int = 0
    recent: deque[int] = Field(default_factory=deque[int])

    def advance(self, row: Observation) -> None:
        while self.recent and self.recent[0] <= row.timestamp_s - 60:
            self.recent.popleft()
        if self.day != row.timestamp_s // 86400:
            self.day = row.timestamp_s // 86400
            self.opening = row.equity_before_usd
            self.volume = Decimal(0)
            self.count = 0
        self.peak = max(self.peak, row.equity_before_usd)


def _evaluate(book: ShadowBook, row: Observation, limits: Limits, *, post: bool, stopped: bool) -> dict[str, Any]:
    trade = row.trade
    asset = trade.symbol.split("/")[0]
    qty = row.fill_quantity if post else trade.quantity
    price = (row.fill_price if post else trade.price) * row.fx_usd
    equity = row.equity_after_usd if post else row.equity_before_usd
    notional = price * qty
    units = book.units.get(asset, Decimal(0)) + (qty if trade.side == "BUY" else -qty)
    exposure = abs(units) * price
    gross = book.gross - book.exposure.get(asset, Decimal(0)) + exposure
    peak = max(book.peak, equity)
    checks: list[dict[str, Any]] = []

    def check(name: str, measured: Decimal | int, ceiling: Decimal | int, divisor: Decimal = Decimal(1)) -> None:
        # Compare ratios by cross multiplication so boundary decisions never depend on rounding.
        checks.append(
            {
                "rule": name,
                "numerator": format(measured, "f") if isinstance(measured, Decimal) else str(measured),
                "denominator": format(divisor, "f"),
                "operator": ">",
                "threshold": format(ceiling, "f") if isinstance(ceiling, Decimal) else str(ceiling),
                "triggered": measured > ceiling * divisor,
            }
        )

    check("kill_switch", int(stopped or limits.kill_switch), 0)
    check("quantity", qty, limits.max_quantity)
    check("notional_usd", notional, limits.max_notional_usd)
    check("exposure_usd", gross, limits.max_exposure_usd)
    check("concentration_bps", exposure * 10000, limits.max_concentration_bps, equity)
    check("trades_60s", len(book.recent) + 1, limits.max_trades_60s)
    check("daily_trades", book.count + 1, limits.max_daily_trades)
    check("daily_notional_usd", book.volume + notional, limits.max_daily_notional_usd)
    check("daily_loss_usd", max(Decimal(0), book.opening - equity), limits.max_daily_loss_usd)
    check("drawdown_bps", (peak - equity) * 10000, limits.max_drawdown_bps, peak)
    check("depeg_bps", abs(row.fx_usd - 1) * 10000, limits.max_depeg_bps)
    check("fx_age_s", row.timestamp_s - row.fx_timestamp_s, limits.max_fx_age_s)
    reasons = [item["rule"] for item in checks if item["triggered"]]
    if post:
        # Replay what actually happened, including fills the shadow rules would have stopped.
        book.units[asset] = units
        book.exposure[asset] = exposure
        book.gross, book.peak = gross, peak
        book.count += 1
        book.volume += notional
        book.recent.append(row.timestamp_s)
        action = "breach" if reasons else "ok"
    else:
        action = "block" if reasons else "allow"
        needs_review = not reasons and notional >= limits.review_notional_usd
        checks.append(
            {
                "rule": "manual_review",
                "numerator": format(notional, "f"),
                "denominator": "1",
                "operator": ">=",
                "threshold": format(limits.review_notional_usd, "f"),
                "triggered": needs_review,
                "eligible": not reasons,
            }
        )
        if needs_review:
            action = "review"
            reasons.append("manual_review")
    return {"action": action, "reasons": reasons, "checks": checks}


def evaluate_fill(book: ShadowBook, row: Observation, limits: Limits, *, kill_switch: bool = False) -> dict[str, Any]:
    """Advance a single account in execution order, including shadow-blocked fills."""
    if book.recent and row.timestamp_s < book.recent[-1]:
        raise ValueError("out_of_order")
    with localcontext() as context:
        context.prec = 160
        book.advance(row)
        pre = _evaluate(book, row, limits, post=False, stopped=kill_switch)
        digest = _hash([limits.digest, row.model_dump(mode="json"), pre])
        post = _evaluate(book, row, limits, post=True, stopped=kill_switch)
    return {"decision_sha256": digest, "pre": pre, "post": post}


def backtest(
    limits: Limits, events: list[Observation], reviews: list[Review], *, kill_switch: bool = False
) -> dict[str, Any]:
    if not 1 <= len(events) <= 10000:
        raise ValueError("invalid_batch_size")
    pending = {review.decision_sha256: review for review in reviews}
    if len(pending) != len(reviews):
        raise ValueError("duplicate_review")
    books: dict[str, ShadowBook] = {}
    seen: dict[tuple[str, str], Observation] = {}
    decisions: list[dict[str, Any]] = []
    totals: Counter[str] = Counter()
    last = -1
    policy = limits.digest
    with localcontext() as context:
        context.prec = 160
        for row in events:
            key = (row.trade.exchange_id, row.trade.trade_id)
            if key in seen:
                if seen[key] != row:
                    raise ValueError("event_conflict")
                totals["duplicates"] += 1
                continue
            if row.timestamp_s < last:
                raise ValueError("out_of_order")
            seen[key] = row
            last = row.timestamp_s
            book = books.setdefault(row.account, ShadowBook())
            result = evaluate_fill(book, row, limits, kill_switch=kill_switch)
            digest, pre, post = result["decision_sha256"], result["pre"], result["post"]
            review = pending.pop(digest, None)
            if review and (pre["action"] != "review" or review.reviewed_at_s < row.timestamp_s):
                raise ValueError("invalid_review")
            verdict = pre["action"]
            if review:
                verdict = "approved_shadow" if review.action == "approve" else "declined"
            totals[verdict] += 1
            totals["post_breaches"] += int(post["action"] == "breach")
            decisions.append(
                {
                    "account": row.account,
                    "exchange_id": key[0],
                    "trade_id": key[1],
                    "timestamp_s": row.timestamp_s,
                    "fx_usd": format(row.fx_usd, "f"),
                    "fx_source": row.fx_source,
                    "decision_sha256": digest,
                    "pre": pre,
                    "post": post,
                    "review": review.model_dump(mode="json") if review else None,
                    "verdict": verdict,
                }
            )
    if pending:
        raise ValueError("unmatched_review")
    return {
        "mode": "shadow",
        "version": limits.version,
        "policy_sha256": policy,
        "limits": limits.model_dump(mode="json"),
        "kill_switch": kill_switch or limits.kill_switch,
        "counts": dict(totals),
        "decisions": decisions,
    }
