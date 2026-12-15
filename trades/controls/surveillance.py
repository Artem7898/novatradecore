"""Retrospective execution quality, trade alerts and access attestations."""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from decimal import Context, Decimal, localcontext
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trades.api.identity import Policy
from trades.controls.reconciliation import Amount, Digest, Identifier, Record, Timestamp, fingerprint
from trades.controls.retention import Quote


class _Value(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")


class Execution(_Value):
    fill: Record
    at: Timestamp
    bid: Amount | None = None
    ask: Amount | None = None
    quote_at: Timestamp | None = None
    benchmark_venue: Identifier | None = None
    counterparty: Identifier | None = None
    multiplier: Amount = Decimal(1)

    @model_validator(mode="after")
    def validate_market(self) -> Self:
        if self.fill.kind != "fill" or self.multiplier <= 0:
            raise ValueError("expected_fill")
        if self.quote_at is None:
            if self.bid is not None or self.ask is not None or self.benchmark_venue is not None:
                raise ValueError("incomplete_quote")
        elif self.quote_at > self.at or self.bid is None or self.ask is None or not 0 < self.bid <= self.ask:
            raise ValueError("invalid_quote")
        return self

    @classmethod
    def from_quotes(
        cls, fill: Record, *, at: int, quotes: Iterable[Quote], max_age_s: int = 5, multiplier: Decimal = Decimal(1)
    ) -> Self:
        """Choose the actionable side of the latest eligible quote per venue as of the execution."""
        if type(at) is not int or type(max_age_s) is not int or max_age_s < 0:
            raise ValueError("invalid_time")
        latest: dict[str, Quote] = {}
        seen: dict[tuple[str, int], Quote] = {}
        for quote in quotes:
            if quote.symbol != fill.symbol or not (at - max_age_s) * 10**9 <= quote.ts_ns <= at * 10**9:
                continue
            previous = latest.get(quote.venue)
            if seen.setdefault((quote.venue, quote.ts_ns), quote) != quote:
                raise ValueError("ambiguous_market_quote")
            if previous is None or previous.ts_ns < quote.ts_ns:
                latest[quote.venue] = quote
        if not latest:
            return cls(fill=fill, at=at, multiplier=multiplier)
        best = min(
            latest.values(), key=lambda q: (q.ask if fill.side == "BUY" else q.bid.copy_negate(), -q.ts_ns, q.venue)
        )
        return cls(
            fill=fill,
            at=at,
            multiplier=multiplier,
            bid=best.bid,
            ask=best.ask,
            quote_at=best.ts_ns // 10**9,
            benchmark_venue=best.venue,
        )


class Rules(_Value):
    max_age_s: int = Field(default=5, ge=0)
    max_adverse_bps: Amount = Field(default=Decimal("25"), ge=0)
    reversal_window_s: int = Field(default=60, ge=0)
    max_fills_60s: int = Field(default=30, ge=1)


_DEFAULT_RULES = Rules()


class Disposition(_Value):
    alert_id: Digest
    reviewer: Identifier
    ticket: Identifier
    decision: Literal["escalate", "dismiss"]
    at: Timestamp


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def report(
    executions: Iterable[Execution], *, rules: Rules = _DEFAULT_RULES, reviews: Iterable[Disposition] = ()
) -> dict[str, Any]:
    """Calculate signed price shortfall by instrument. Never pool different quote units."""
    actions: dict[str, Disposition] = {}
    for review in reviews:
        if review.alert_id in actions:
            raise ValueError("duplicate_disposition")
        actions[review.alert_id] = review
    seen: dict[str, Execution] = {}
    recent: dict[str, deque[int]] = defaultdict(deque)
    contra: dict[tuple[str, str, Decimal, Decimal, str], Execution] = {}
    rows: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    costs: dict[str, Decimal] = defaultdict(Decimal)
    volume: dict[str, Decimal] = defaultdict(Decimal)
    totals: Counter[str] = Counter()
    last = -1
    policy = rules.model_dump(mode="json")
    with localcontext(Context(prec=160)):
        for trade in executions:
            f = trade.fill
            if f.price is None or f.side is None:
                raise ValueError("missing_execution_price")
            if f.key in seen:
                if trade != seen[f.key]:
                    raise ValueError("conflicting_execution")
                totals["duplicates"] += 1
                continue
            if trade.at < last:
                raise ValueError("out_of_order_execution")
            seen[f.key] = trade
            last = trade.at
            qty = f.quantity * trade.multiplier
            volume[f.symbol] += qty * f.price
            triggers: dict[str, str | None] = {}
            benchmark = trade.ask if f.side == "BUY" else trade.bid
            shortfall = bps = None
            if trade.quote_at is None or benchmark is None:
                triggers["missing_quote"] = None
            elif trade.at - trade.quote_at > rules.max_age_s:
                triggers["stale_quote"] = None
            else:
                totals["benchmarked"] += 1
                adverse = f.price - benchmark if f.side == "BUY" else benchmark - f.price
                shortfall = adverse * qty
                costs[f.symbol] += shortfall
                bps = (adverse * 10000 / benchmark).quantize(Decimal("0.000001"))
                if adverse * 10000 > benchmark * rules.max_adverse_bps:
                    triggers["adverse_execution"] = None
            if trade.counterparty == f.account:
                triggers["self_trade"] = None
            # Same economic owner, equal quantity and price, opposite sides, across venues.
            terms = (f.account, f.symbol, f.price, qty)
            prior = contra.get((*terms, "SELL" if f.side == "BUY" else "BUY"))
            if prior and trade.at - prior.at <= rules.reversal_window_s:
                triggers["rapid_reversal"] = prior.fill.key
            contra[(*terms, f.side)] = trade
            window = recent[f.account]
            while window and window[0] <= trade.at - 60:
                window.popleft()
            window.append(trade.at)
            if len(window) > rules.max_fills_60s:
                triggers["high_velocity"] = None
            rows.append(
                {
                    "key": f.key,
                    "at": trade.at,
                    "fill": f.model_dump(mode="json"),
                    "multiplier": _fmt(trade.multiplier),
                    "benchmark_venue": trade.benchmark_venue,
                    "quote_at": trade.quote_at,
                    "fills_60s": len(window),
                    "reference_price": _fmt(benchmark) if benchmark is not None else None,
                    "adverse_bps": _fmt(bps) if bps is not None else None,
                    "shortfall_quote": _fmt(shortfall) if shortfall is not None else None,
                }
            )
            for reason, related in triggers.items():
                alert_id = fingerprint(
                    ["surveillance-v1", policy, trade.model_dump(mode="json"), reason, related, len(window)]
                )
                action = actions.pop(alert_id, None)
                if action and (action.reviewer == f.account or action.at < trade.at):
                    raise ValueError("invalid_disposition")
                if not action:
                    totals["pending"] += 1
                alerts.append(
                    {
                        "id": alert_id,
                        "key": f.key,
                        "reason": reason,
                        "related": related,
                        "review": action.model_dump(mode="json") if action else None,
                    }
                )
    if actions:
        raise ValueError("unknown_alert")
    return {
        "version": "surveillance-v1",
        "rules": policy,
        "inputs_sha256": fingerprint([policy, [row.model_dump(mode="json") for row in seen.values()]]),
        "executions": rows,
        "alerts": alerts,
        "summary": {
            "fills": len(rows),
            "benchmarked": totals["benchmarked"],
            "duplicates": totals["duplicates"],
            "alerts": len(alerts),
            "pending": totals["pending"],
            "notional_by_symbol": {key: _fmt(amount) for key, amount in volume.items()},
            "shortfall_by_symbol": {key: _fmt(amount) for key, amount in costs.items()},
        },
    }


class Grant(_Value):
    subject_digest: Digest
    kind: Literal["person", "service", "api_key"]
    tenant: str
    client_digest: Digest | None
    scopes: tuple[str, ...]
    venues: tuple[str, ...]

    @property
    def id(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class Attestation(_Value):
    grant_id: Digest
    reviewer: Identifier
    decision: Literal["retain", "revoke"]
    at: Timestamp
    ticket: Identifier


def _subject(kind: str, name: str) -> str:
    return hashlib.sha256(f"{kind}:{name}".encode()).hexdigest()


def grants(policy: Policy) -> tuple[Grant, ...]:
    """Project only permission metadata, using the same subject hashes as the v2 API."""
    result: list[Grant] = []
    for name, client in policy.clients.items():
        result.append(
            Grant(
                subject_digest=_subject("api_key", name),
                kind="api_key",
                tenant=client.tenant,
                client_digest=None,
                scopes=tuple(sorted(set(client.scopes))),
                venues=tuple(sorted(policy.tenants[client.tenant].exchanges)),
            )
        )
    for name, subject in policy.subjects.items():
        result.append(
            Grant(
                subject_digest=_subject(subject.kind, name),
                kind=subject.kind,
                tenant=subject.tenant,
                client_digest=fingerprint(subject.client_id),
                scopes=tuple(sorted(set(subject.scopes))),
                venues=tuple(sorted(policy.tenants[subject.tenant].exchanges)),
            )
        )
    return tuple(sorted(result, key=lambda grant: grant.id))


def review_access(
    policy: Policy, reviews: Iterable[Attestation], *, at: int, valid_for_s: int = 90 * 86400
) -> dict[str, Any]:
    """A review report cannot grant or revoke credentials."""
    if type(at) is not int or at < 0 or type(valid_for_s) is not int or valid_for_s < 1:
        raise ValueError("invalid_review_window")
    evidence: dict[str, Attestation] = {}
    for review in reviews:
        if review.grant_id in evidence or review.at > at:
            raise ValueError("duplicate_or_future_attestation")
        evidence[review.grant_id] = review
    rows: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for grant in grants(policy):
        item = evidence.pop(grant.id, None)
        if item is None:
            status = "unreviewed"
        elif _subject(grant.kind, item.reviewer) == grant.subject_digest:
            raise ValueError("self_attestation")
        elif item.decision == "revoke":
            status = "revocation_required"
        elif at - item.at >= valid_for_s:
            status = "expired"
        else:
            status = "retained"
        counts[status] += 1
        rows.append(
            {
                "id": grant.id,
                "grant": grant.model_dump(mode="json"),
                "status": status,
                "review": item.model_dump(mode="json") if item else None,
            }
        )
    return {
        "at": at,
        "valid_for_s": valid_for_s,
        "summary": dict(counts),
        "grants": rows,
        "unmatched": sorted(evidence),
    }
