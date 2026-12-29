"""Join the reference, quote, rollout and limit checks before reserving a paper order."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from trades.controls.journal import LIVE, Request, Review, Snapshot, Terms
from trades.controls.limits import Funds, Holding, LimitBook, Order, Scope, pretrade
from trades.controls.market import MarketData, Quote, ReferenceData, valid_price
from trades.controls.rollout import RolloutStore


@dataclass(frozen=True)
class Feed:
    market: MarketData
    usd_fx: Quote  # Explicit rate per quote currency, including stablecoins.


def scope(r: Request, t: Terms) -> Scope:
    return Scope(r.firm, r.desk, r.strategy, r.trader, t.symbol)


def _pending(r: Request, t: Terms, quantity: Decimal) -> Order:
    return Order(
        scope(r, t), r.owner, r.side, quantity * t.multiplier, r.price * t.usd_fx, r.wash_group or "", t.fee_bps
    )


@dataclass(frozen=True)
class Policy:
    instruments: ReferenceData
    flags: RolloutStore
    limits: LimitBook
    capital: Mapping[str, Funds]
    quotes: Mapping[tuple[str, str], Feed]
    max_age: timedelta = timedelta(seconds=30)
    collar_bps: Decimal = Decimal(100)
    last_bps: Decimal = Decimal(200)

    def feed(self, venue: str, symbol: str, at: datetime) -> Feed:
        feed = self.quotes.get((venue, symbol))
        if feed is None or (feed.market.venue, feed.market.symbol) != (venue, symbol):
            raise ValueError("missing_venue_feed")
        if not timedelta(0) <= at - feed.usd_fx.at <= self.max_age:
            raise ValueError("invalid_fx_age")
        return feed

    def check(self, r: Request, orders: Iterable[Snapshot], at: datetime) -> tuple[Terms, Review]:
        with localcontext() as ctx:
            ctx.prec = 256
            decision = self.flags.decide(r.strategy, r.owner)
            if not decision.allowed or decision.color is None:
                raise ValueError(decision.reason)
            i = self.instruments.resolve(r.venue, r.venue_symbol)
            i.validate_order(r.price, r.quantity, at)
            feed = self.feed(r.venue, i.symbol, at)
            selected = valid_price(i, r.price, feed.market, at, max_age=self.max_age, collar_bps=self.collar_bps)
            last = feed.market.last
            if not 0 <= self.last_bps <= 10000:
                raise ValueError("invalid_last_collar")
            if last and (
                last.at > at
                or (at - last.at <= self.max_age and abs(r.price - last.price) * 10000 > last.price * self.last_bps)
            ):
                raise ValueError("last_price_deviation")
            t = Terms(
                symbol=i.symbol,
                tick=i.tick_size,
                lot=i.lot_size,
                multiplier=i.multiplier,
                fee_bps=i.taker_fee_bps,
                usd_fx=feed.usd_fx.price,
            )
            caps = self.capital.get(r.owner)
            if caps is None:
                raise ValueError("unknown_owner")
            pending: list[Order] = []
            recent: list[Scope] = []
            positions: dict[tuple[Scope, str], Decimal] = {}
            marks: dict[Scope, Decimal] = {}
            cash = caps.buying_power
            for s in orders:
                old = s.request
                if old.client_id == r.client_id:
                    continue
                k = scope(old, s.terms)
                if s.at > at - timedelta(minutes=1):
                    recent.append(k)
                if s.state in LIVE:
                    pending.append(_pending(old, s.terms, s.remaining))
                if s.filled:
                    sign = 1 if old.side == "BUY" else -1
                    if old.owner == r.owner:
                        cash -= sign * s.turnover_usd + s.fees_usd
                    positions[k, old.owner] = (
                        positions.get((k, old.owner), Decimal(0)) + sign * s.filled * s.terms.multiplier
                    )
                    source = self.feed(old.venue, s.terms.symbol, at)
                    value = source.market.select(at, max_age=self.max_age).price * source.usd_fx.price
                    marks[k] = max(marks.get(k, Decimal(0)), value)
            holdings = [Holding(k, owner, q, marks[k]) for (k, owner), q in positions.items() if q]
            used = sum((abs(h.quantity) * h.mark for h in holdings if h.owner == r.owner), Decimal(0))
            net = sum(
                (h.quantity for h in holdings if h.owner == r.owner and h.scope.instrument == t.symbol), Decimal(0)
            )
            margin = caps.margin_available - used * caps.margin_bps / 10000
            available = Funds(
                max(Decimal(0), cash),
                max(Decimal(0), margin),
                max(Decimal(0), caps.locate_for(t.symbol) + min(Decimal(0), net)),
                caps.margin_bps,
            )
            result = pretrade(
                _pending(r, t, r.quantity),
                mark=selected.price * t.usd_fx,
                funds=available,
                rules=self.limits.active.rules,
                active=pending,
                holdings=holdings,
                recent=recent,
            )
            if not result.allowed:
                raise ValueError(",".join(result.reasons))
            return t, Review(
                price=selected.price,
                source=selected.source,
                quote_at=selected.at,
                rollout=decision.revision,
                color=decision.color,
                limits_hash=self.limits.active.digest,
            )
