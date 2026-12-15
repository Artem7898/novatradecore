"""Offline comparison of two independently normalized books and review of breaks."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable
from decimal import Context, Decimal, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, model_validator

if TYPE_CHECKING:
    from trades.models import Position, Trade


def _amount(raw: object) -> Decimal:
    if isinstance(raw, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,18})?", raw):
        raw = Decimal(raw)
    if not isinstance(raw, Decimal) or not raw.is_finite() or (raw.is_zero() and raw.is_signed()):
        raise ValueError("invalid_decimal")
    exponent = raw.as_tuple().exponent
    if not isinstance(exponent, int) or not -18 <= exponent < 20 or raw.adjusted() >= 20:
        raise ValueError("decimal_out_of_range")
    return raw


Amount = Annotated[
    Decimal,
    BeforeValidator(_amount),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:/@+-]{1,160}$")]
Timestamp = Annotated[int, Field(ge=0, lt=253402300800)]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Kind = Literal["order", "fill", "position", "balance"]
State = Literal["open", "in_review", "matched", "resolved"]


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")


def fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class Record(_Model):
    """Use the same venue-native reference on both sides. Inventory uses ref=symbol."""

    kind: Kind
    venue: Identifier
    account: Identifier
    ref: Identifier
    symbol: Identifier
    quantity: Amount
    side: Literal["BUY", "SELL"] | None = None
    price: Amount | None = None
    order_id: Identifier | None = None
    status: Annotated[str, Field(pattern=r"^[A-Z_]{1,32}$")] | None = None
    filled: Amount | None = None
    available: Amount | None = None
    fee: Amount | None = None
    fee_asset: Identifier | None = None

    @model_validator(mode="after")
    def shape(self) -> Self:
        if self.kind in ("fill", "order"):
            if self.quantity <= 0 or not self.side or (self.price is not None and self.price <= 0):
                raise ValueError("invalid_execution_terms")
        elif self.side is not None or self.price is not None or self.ref != self.symbol:
            raise ValueError("invalid_inventory")
        if self.kind == "order":
            if not self.status or self.filled is None or not 0 <= self.filled <= self.quantity:
                raise ValueError("invalid_order")
        elif self.status is not None or self.filled is not None:
            raise ValueError("unexpected_order_fields")
        if self.kind == "fill":
            if self.price is None or (self.fee is None) != (self.fee_asset is None):
                raise ValueError("invalid_fill")
        elif self.order_id is not None or self.fee is not None or self.fee_asset is not None:
            raise ValueError("unexpected_fill_fields")
        if self.available is not None and self.kind != "balance":
            raise ValueError("unexpected_available")
        return self

    @property
    def key(self) -> str:
        return fingerprint((self.venue, self.account, self.kind, self.ref))

    @classmethod
    def from_trade(cls, trade: Trade, *, account: str, order_id: str | None = None) -> Self:
        """The v1 table has no account, parent order or guaranteed execution time."""
        return cls.model_validate(
            {
                "kind": "fill",
                "venue": trade.exchange_id,
                "account": account,
                "ref": trade.trade_id,
                "symbol": trade.symbol,
                "side": trade.side,
                "quantity": trade.quantity,
                "price": trade.price,
                "order_id": order_id,
            }
        )

    @classmethod
    def from_position(cls, position: Position, *, venue: str) -> Self:
        return cls(
            kind="position",
            venue=venue,
            account=position.book.account,
            ref=position.asset,
            symbol=position.asset,
            quantity=position.quantity,
        )


class Difference(_Model):
    field: str
    local: str | None
    venue: str | None
    # A difference of two signed numeric(38,18) values can require a 39th digit.
    delta: str | None = None


class Break(_Model):
    id: Digest
    state: State
    local: Record | None
    venue: Record | None
    differences: tuple[Difference, ...]
    opened_at: Timestamp
    updated_at: Timestamp
    owner: Identifier | None = None
    reviewer: Identifier | None = None
    ticket: Identifier | None = None


class Comparison(_Model):
    mode: Literal["event", "periodic"]
    at: Timestamp
    local: tuple[Record, ...]
    venue: tuple[Record, ...]


class Review(_Model):
    mode: Literal["assign", "resolve"]
    at: Timestamp
    id: Digest
    actor: Identifier
    ticket: Identifier | None = None


class _Snapshot(_Model):
    version: Literal[1]
    journal: tuple[Comparison | Review, ...]
    sha256: Digest


def _index(rows: tuple[Record, ...]) -> dict[str, Record]:
    indexed = {row.key: row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError("duplicate_reference")
    return indexed


def _text(value: object) -> str | None:
    if value is None:
        return None
    return format(value, "f") if isinstance(value, Decimal) else str(value)


def _compare(local: Record | None, venue: Record | None) -> tuple[Difference, ...]:
    if local is None or venue is None:
        return (
            Difference(
                field="missing_local" if local is None else "missing_venue",
                local=local.ref if local else None,
                venue=venue.ref if venue else None,
            ),
        )
    differences: list[Difference] = []
    with localcontext(Context(prec=50)):
        observed = venue.model_dump()
        for name, left in local.model_dump().items():
            right = observed[name]
            if left != right:
                delta = format(right - left, "f") if isinstance(right, Decimal) and isinstance(left, Decimal) else None
                differences.append(Difference(field=name, local=_text(left), venue=_text(right), delta=delta))
    return tuple(differences)


class BreakQueue:
    """Single-writer journal. Matching data alone cannot close a case."""

    def __init__(self) -> None:
        self._journal: list[Comparison | Review] = []
        self._cases: dict[str, Break] = {}
        self._observed: dict[str, tuple[int, Record | None, Record | None]] = {}
        self._last_periodic: int | None = None

    @property
    def journal(self) -> tuple[Comparison | Review, ...]:
        return tuple(self._journal)

    @property
    def cases(self) -> tuple[Break, ...]:
        return tuple(self._cases.values())

    @property
    def pending(self) -> tuple[Break, ...]:
        return tuple(case for case in self.cases if case.state != "resolved")

    def event(self, local: Record | None, venue: Record | None, *, at: int) -> Break | None:
        """Compare one key after a fill, cancel, correction or inventory update."""
        change = Comparison(mode="event", at=at, local=(local,) if local else (), venue=(venue,) if venue else ())
        changes = self._apply(change)
        return changes[0] if changes else None

    def periodic(self, local: Iterable[Record], venue: Iterable[Record], *, at: int) -> list[Break]:
        """Compare the union of keys from two complete, aligned snapshots."""
        return self._apply(Comparison(mode="periodic", at=at, local=tuple(local), venue=tuple(venue)))

    def run_due(
        self, fetch: Callable[[], tuple[Iterable[Record], Iterable[Record]]], *, at: int, every_s: int = 300
    ) -> list[Break] | None:
        """A scheduler calls this tick. Failed reads never advance the checkpoint."""
        if type(every_s) is not int or every_s < 1 or type(at) is not int or not 0 <= at < 253402300800:
            raise ValueError("invalid_schedule")
        if self._last_periodic is not None and at < self._last_periodic + every_s:
            return None
        local, venue = fetch()
        return self.periodic(local, venue, at=at)

    def _apply(self, change: Comparison) -> list[Break]:
        local, venue = _index(change.local), _index(change.venue)
        keys = sorted(local.keys() | venue.keys())
        if change.mode == "event" and len(keys) != 1:
            raise ValueError("event_requires_one_key")
        if change.mode == "periodic" and self._last_periodic is not None and change.at < self._last_periodic:
            raise ValueError("stale_snapshot")
        # Validate the entire batch before modifying the queue or its high-water marks.
        updates: dict[str, Break] = {}
        issues: list[Break] = []
        for key in keys:
            left, right = local.get(key), venue.get(key)
            prior = self._cases.get(key)
            seen = self._observed.get(key)
            if seen and (change.at < seen[0] or (prior and change.at < prior.updated_at)):
                raise ValueError("stale_observation")
            if seen and change.at == seen[0] and (left, right) != seen[1:]:
                raise ValueError("ambiguous_observation")
            differences = _compare(left, right)
            if not differences and (not prior or prior.state == "resolved"):
                continue
            active = prior if prior and prior.state != "resolved" else None
            owner = active.owner if active else None
            case = Break(
                id=key,
                state=("in_review" if owner else "open") if differences else "matched",
                local=left,
                venue=right,
                differences=differences,
                owner=owner,
                opened_at=active.opened_at if active else change.at,
                updated_at=change.at,
            )
            updates[key] = case
            if differences:
                issues.append(case)
        self._cases.update(updates)
        self._observed.update({key: (change.at, local.get(key), venue.get(key)) for key in keys})
        if change.mode == "periodic":
            self._last_periodic = change.at
        self._journal.append(change)
        return issues

    def assign(self, case_id: str, *, owner: str, at: int) -> Break:
        return self._review(Review(mode="assign", id=case_id, actor=owner, at=at))

    def resolve(self, case_id: str, *, reviewer: str, ticket: str, at: int) -> Break:
        return self._review(Review(mode="resolve", id=case_id, actor=reviewer, ticket=ticket, at=at))

    def _review(self, change: Review) -> Break:
        case = self._cases.get(change.id)
        if not case or case.state == "resolved" or change.at < case.updated_at:
            raise ValueError("invalid_case_or_time")
        if change.mode == "assign":
            if change.ticket or case.owner is not None:
                raise ValueError("already_assigned")
            updated = case.model_copy(
                update={
                    "updated_at": change.at,
                    "state": "in_review" if case.differences else "matched",
                    "owner": change.actor,
                }
            )
        else:
            if case.state != "matched" or not case.owner or change.actor == case.owner or not change.ticket:
                raise ValueError("match_and_independent_review_required")
            updated = case.model_copy(
                update={
                    "updated_at": change.at,
                    "state": "resolved",
                    "reviewer": change.actor,
                    "ticket": change.ticket,
                }
            )
        self._cases[case.id] = updated
        self._journal.append(change)
        return updated

    def save(self, path: Path) -> None:
        """Atomically replace a private local checkpoint. No cross-process locking."""
        payload = [entry.model_dump(mode="json") for entry in self._journal]
        data = json.dumps(
            {"version": 1, "journal": payload, "sha256": fingerprint(payload)}, separators=(",", ":")
        ).encode()
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("checkpoint_too_large")
        with NamedTemporaryFile(dir=path.parent, delete=False) as target:
            try:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
                target.close()
                os.replace(target.name, path)
            finally:
                Path(target.name).unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path) -> Self:
        with path.open("rb") as source:
            data = source.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("checkpoint_too_large")
        snapshot = _Snapshot.model_validate_json(data)
        if fingerprint([entry.model_dump(mode="json") for entry in snapshot.journal]) != snapshot.sha256:
            raise ValueError("checkpoint_digest_mismatch")
        queue = cls()
        for entry in snapshot.journal:
            if isinstance(entry, Comparison):
                queue._apply(entry)
            else:
                queue._review(entry)
        return queue
