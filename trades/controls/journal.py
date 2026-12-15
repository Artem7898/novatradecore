"""Versioned paper-order events. One total order per independent paper book."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from trades.models import PaperBook, PaperEvent, PaperOrder

Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_./:-]{1,64}$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Side = Literal["BUY", "SELL"]
State = Literal["created", "sent", "acked", "partially_filled", "filled", "canceled", "rejected", "expired"]
LIVE = frozenset({"created", "sent", "acked", "partially_filled"})


class Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Request(Value):
    client_id: Key
    owner: Key
    venue: Key
    venue_symbol: Key
    firm: Key
    desk: Key
    strategy: Key
    trader: Key
    side: Side
    price: Amount
    quantity: Amount
    replaces: Key | None = None
    wash_group: Key | None = None


class Terms(Value):
    symbol: Key
    tick: Amount
    lot: Amount
    multiplier: Amount
    fee_bps: Annotated[Decimal, Field(ge=0, le=10000, max_digits=24, decimal_places=18)]
    usd_fx: Amount


class Review(Value):
    price: Amount
    source: Key
    quote_at: AwareDatetime
    rollout: int = Field(ge=1)
    color: Literal["blue", "green"]
    limits_hash: str = Field(pattern="^[a-f0-9]{64}$")


class Created(Value):
    kind: Literal["created"] = "created"
    request: Request
    terms: Terms
    review: Review


class Sent(Value):
    kind: Literal["sent"] = "sent"
    review: Review


class Ack(Value):
    kind: Literal["acked"] = "acked"
    venue_id: Key


class Fill(Value):
    kind: Literal["fill"] = "fill"
    fill_id: Key
    price: Amount
    quantity: Amount


class Closed(Value):
    kind: Literal["canceled", "rejected", "expired"]
    reason: Key


Payload = Annotated[Created | Sent | Ack | Fill | Closed, Field(discriminator="kind")]


class Event(Value):
    version: Literal[1] = 1
    book: Key
    sequence: int = Field(gt=0)
    at: AwareDatetime
    client_id: Key
    previous: str = Field(pattern="^([a-f0-9]{64})?$")
    data: Payload


# Historical readers are retained when a new writer version is introduced.
SCHEMAS = {1: TypeAdapter(Event)}


class Snapshot(Value):
    request: Request
    terms: Terms
    at: AwareDatetime
    state: State = "created"
    venue_id: Key | None = None
    filled: Decimal = Decimal(0)
    turnover_usd: Decimal = Decimal(0)
    fees_usd: Decimal = Decimal(0)
    revision: int = 1

    @property
    def remaining(self) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = 96
            return self.request.quantity - self.filled


def canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def digest(event: Event) -> str:
    return hashlib.sha256(canonical(event.model_dump(mode="json"))).hexdigest()


def decode(raw: dict[str, object]) -> Event:
    version = raw.get("version")
    if type(version) is not int or version not in SCHEMAS:
        raise ValueError("unknown_event_version")
    return SCHEMAS[version].validate_json(canonical(raw))


def evolve(current: Snapshot | None, event: Event) -> Snapshot:
    d = event.data
    if isinstance(d, Created):
        if (
            current is not None
            or d.request.client_id != event.client_id
            or d.request.firm != event.book
            or d.review.quote_at > event.at
        ):
            raise ValueError("invalid_creation")
        return Snapshot(request=d.request, terms=d.terms, at=event.at)
    if current is None or current.request.client_id != event.client_id or current.state not in LIVE:
        raise ValueError("illegal_transition")
    state = current.state
    patch: dict[str, object] = {"revision": current.revision + 1, "state": d.kind}
    if isinstance(d, Sent):
        if state != "created" or d.review.quote_at > event.at:
            raise ValueError("illegal_send")
    elif isinstance(d, Ack):
        if state != "sent":
            raise ValueError("illegal_ack")
        patch["venue_id"] = d.venue_id
    elif isinstance(d, Closed):
        if d.kind == "rejected" and state not in ("created", "sent"):
            raise ValueError("illegal_rejection")
    else:
        if state not in ("acked", "partially_filled"):
            raise ValueError("fill_without_ack")
        t = current.terms
        with localcontext() as ctx:
            ctx.prec = 224
            if d.quantity > current.remaining or d.quantity % t.lot or d.price % t.tick:
                raise ValueError("invalid_fill_size_or_tick")
            r = current.request
            if (r.side == "BUY" and d.price > r.price) or (r.side == "SELL" and d.price < r.price):
                raise ValueError("outside_limit")
            gross = d.price * d.quantity * t.multiplier * t.usd_fx
            patch.update(
                state="filled" if d.quantity == current.remaining else "partially_filled",
                filled=current.filled + d.quantity,
                turnover_usd=current.turnover_usd + gross,
                fees_usd=current.fees_usd + gross * t.fee_bps / 10000,
            )
    return current.model_copy(update=patch)


def key(client_id: str, venue: str, d: Payload) -> str:
    if isinstance(d, Fill):
        # Length prefix distinguishes venue and fill identifiers containing colons.
        return f"fill:{len(venue)}:{venue}:{d.fill_id}"
    return f"{d.kind}:{client_id}"


def read_snapshot(row: PaperOrder) -> Snapshot:
    s = Snapshot.model_validate_json(canonical(row.snapshot))
    if row.state != s.state or row.client_id != s.request.client_id:
        raise ValueError("projection_mismatch")
    return s


def validate_replacement(r: Request, prior: Snapshot | None, already_replaced: bool) -> None:
    if not prior or prior.state != "canceled" or already_replaced or r.quantity > prior.remaining:
        raise ValueError("invalid_replacement")
    old = prior.request
    if (
        r.replaces != old.client_id
        or r.model_copy(
            update={"client_id": old.client_id, "price": old.price, "quantity": old.quantity, "replaces": old.replaces}
        )
        != old
    ):
        raise ValueError("invalid_replacement")


def fold(book: str, events: Iterable[Event]) -> tuple[dict[str, Snapshot], str]:
    orders: dict[str, Snapshot] = {}
    seen: set[str] = set()
    replaced: set[str] = set()
    previous = ""
    at: datetime | None = None
    for seq, event in enumerate(events, 1):
        if (
            event.book != book
            or event.previous != previous
            or event.sequence != seq
            or (at is not None and event.at < at)
        ):
            raise ValueError("broken_sequence")
        current = evolve(orders.get(event.client_id), event)
        k = key(event.client_id, current.request.venue, event.data)
        if k in seen:
            raise ValueError("duplicate_event")
        if isinstance(event.data, Created) and (old := current.request.replaces):
            validate_replacement(current.request, orders.get(old), old in replaced)
            replaced.add(old)
        seen.add(k)
        orders[event.client_id] = current
        previous = digest(event)
        at = event.at
    return orders, previous


def read_events(book: str, *, after: int = 0) -> Iterable[Event]:
    """Resumable at-least-once delivery. Acknowledge a sequence only after commit."""
    if after < 0:
        raise ValueError("negative_cursor")
    for row in PaperEvent.objects.filter(book_id=book, sequence__gt=after).order_by("sequence").iterator():
        event = decode(row.envelope)
        if (
            digest(event) != row.digest
            or event.sequence != row.sequence
            or row.client_id != event.client_id
            or row.happened != event.at
            or event.book != book
        ):
            raise ValueError("event_mismatch")
        yield event


def verify(book: str) -> dict[str, Snapshot]:
    """Validate the log and compare it with the materialized projection under the writer lock."""
    from django.db import transaction

    with transaction.atomic():
        head = PaperBook.objects.select_for_update().get(pk=book)
        events = list(read_events(book))
        orders, tail = fold(book, events)
        persisted = {row.client_id: read_snapshot(row) for row in PaperOrder.objects.filter(book=head)}
        if len(events) != head.revision or tail != head.digest or orders != persisted:
            raise ValueError("projection_mismatch")
        return orders
