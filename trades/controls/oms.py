"""A synchronous paper OMS. This module deliberately has no live transport."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db import connection, transaction
from django.utils.timezone import now

from trades.controls.gate import Policy
from trades.controls.journal import (
    LIVE,
    Ack,
    Closed,
    Created,
    Event,
    Fill,
    Payload,
    Request,
    Sent,
    Snapshot,
    decode,
    digest,
    evolve,
    key,
    read_snapshot,
    validate_replacement,
)
from trades.controls.venue import PaperVenue, VenueAck, VenueError, VenueOrder, resolve_uncertain
from trades.models import PaperBook, PaperEvent, PaperOrder


def _require_commit_boundary() -> None:
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("transport_requires_autocommit")


def _wire(s: Snapshot) -> VenueOrder:
    r = s.request
    return VenueOrder(r.client_id, s.terms.symbol, r.side, r.quantity, r.price)


def _locked(name: str) -> PaperBook:
    head, _ = PaperBook.objects.select_for_update().get_or_create(pk=name)
    return head


def _get(head: PaperBook, client_id: str) -> Snapshot:
    return read_snapshot(PaperOrder.objects.get(book=head, client_id=client_id))


def _append(head: PaperBook, r: Request, current: Snapshot | None, d: Payload, at: datetime) -> Snapshot:
    event_key = key(r.client_id, r.venue, d)
    last = PaperEvent.objects.filter(book=head, sequence=head.revision).first()
    if head.revision and (not last or last.digest != head.digest or last.happened > at):
        raise ValueError("invalid_head_or_clock")
    event = Event(
        book=head.name, sequence=head.revision + 1, at=at, client_id=r.client_id, previous=head.digest, data=d
    )
    updated = evolve(current, event)
    head.revision = event.sequence
    head.digest = digest(event)
    PaperEvent.objects.create(
        book=head,
        sequence=event.sequence,
        event_key=event_key,
        client_id=r.client_id,
        happened=at,
        digest=head.digest,
        envelope=event.model_dump(mode="json"),
    )
    head.save(update_fields=["revision", "digest"])
    PaperOrder.objects.update_or_create(
        book=head, client_id=r.client_id, defaults={"state": updated.state, "snapshot": updated.model_dump(mode="json")}
    )
    return updated


@dataclass(frozen=True)
class PaperOMS:
    """Use a dedicated venue instance per firm. Idempotency keys are firm-wide."""

    firm: str
    venue: PaperVenue
    policy: Policy
    clock: Callable[[], datetime] = now

    def __post_init__(self) -> None:
        if type(self.venue) is not PaperVenue:
            raise ValueError("paper_only")

    def _check(self, s: Snapshot) -> None:
        if s.request.venue != self.venue.name or s.request.firm != self.firm:
            raise ValueError("wrong_venue_or_firm")

    def snapshot(self, client_id: str) -> Snapshot:
        s = read_snapshot(PaperOrder.objects.get(book_id=self.firm, client_id=client_id))
        self._check(s)
        return s

    @transaction.atomic
    def create(self, r: Request) -> Snapshot:
        if r.firm != self.firm or r.venue != self.venue.name:
            raise ValueError("wrong_venue_or_firm")
        head = _locked(self.firm)
        existing = PaperOrder.objects.filter(book=head, client_id=r.client_id).first()
        if existing:
            current = read_snapshot(existing)
            if current.request != r:
                raise ValueError("client_id_conflict")
            return current
        orders = [read_snapshot(row) for row in PaperOrder.objects.filter(book=head)]
        if r.replaces:
            old = next((o for o in orders if o.request.client_id == r.replaces), None)
            validate_replacement(r, old, any(s.request.replaces == r.replaces for s in orders))
        at = self.clock()
        terms, review = self.policy.check(r, orders, at)
        VenueOrder(r.client_id, terms.symbol, r.side, r.quantity, r.price)
        return _append(head, r, None, Created(request=r, terms=terms, review=review), at)

    @transaction.atomic
    def _reserve_send(self, client_id: str) -> tuple[Snapshot, bool]:
        head = _locked(self.firm)
        current = _get(head, client_id)
        self._check(current)
        if current.state != "created":
            return current, False
        at = self.clock()
        orders = (read_snapshot(x) for x in PaperOrder.objects.filter(book=head))
        t, review = self.policy.check(current.request, orders, at)
        if current.terms != t:
            raise ValueError("terms_changed")
        return _append(head, current.request, current, Sent(review=review), at), True

    @transaction.atomic
    def _record(self, client_id: str, d: Ack | Fill | Closed) -> Snapshot:
        head = _locked(self.firm)
        current = _get(head, client_id)
        self._check(current)
        prior = PaperEvent.objects.filter(book=head, event_key=key(client_id, self.venue.name, d)).first()
        if prior:
            recorded = decode(prior.envelope)
            if recorded.client_id != client_id or recorded.data != d:
                raise ValueError("event_conflict")
            return current
        return _append(head, current.request, current, d, self.clock())

    def _receipt(self, s: Snapshot, ack: VenueAck) -> Snapshot:
        if ack.client_order_id != s.request.client_id or (s.venue_id and ack.venue_order_id != s.venue_id):
            raise ValueError("receipt_mismatch")
        if ack.status == "CANCELED":
            return self._record(s.request.client_id, Closed(kind="canceled", reason="venue"))
        return self._record(s.request.client_id, Ack(venue_id=ack.venue_order_id))

    def submit(self, client_id: str) -> Snapshot:
        _require_commit_boundary()
        # Commit the intent before transport. Only the winning writer can dispatch.
        s, send = self._reserve_send(client_id)
        if not send:
            return self.reconcile(client_id) if s.state == "sent" else s
        try:
            ack = self.venue.submit(_wire(s))
        except VenueError as exc:
            if exc.uncertain or exc.code == "id_conflict":
                raise
            return self._record(client_id, Closed(kind="rejected", reason=exc.code))
        return self._receipt(s, ack)

    def reconcile(self, client_id: str) -> Snapshot:
        s = self.snapshot(client_id)
        if s.state not in LIVE or s.state == "created":
            return s
        ack = resolve_uncertain(self.venue, client_id, "submit")
        if not self.venue.matches(_wire(s)):
            raise VenueError("id_conflict", uncertain=True)
        return self._receipt(s, ack)

    def cancel(self, client_id: str) -> Snapshot:
        s = self.snapshot(client_id)
        if s.state == "canceled":
            return s
        if s.state not in LIVE:
            raise ValueError("already_terminal")
        if s.state == "created":
            return self._withdraw(client_id, "canceled")
        _require_commit_boundary()
        if not self.venue.matches(_wire(s)):
            raise VenueError("unresolved", uncertain=True)
        return self._receipt(s, self.venue.cancel(client_id))

    @transaction.atomic
    def _withdraw(self, client_id: str, kind: str) -> Snapshot:
        s = _get(_locked(self.firm), client_id)
        self._check(s)
        if s.state != "created":
            raise ValueError("no_longer_local")
        return self._record(client_id, Closed(kind="expired" if kind == "expired" else "canceled", reason="local"))

    def expire(self, client_id: str) -> Snapshot:
        """Only local intents can expire without a venue response."""
        return self._withdraw(client_id, "expired")

    def replace(self, old_id: str, new_id: str, *, price: Decimal, quantity: Decimal) -> Snapshot:
        prior = self.snapshot(old_id)
        if old_id == new_id or quantity > prior.remaining:
            raise ValueError("invalid_replacement")
        data = prior.request.model_dump()
        data.update(client_id=new_id, price=price, quantity=quantity, replaces=old_id)
        order = Request.model_validate(data)
        # Never send the replacement on a missing cancel ACK. A subsequent risk
        # rejection leaves the original canceled; cancel-replace is two phase.
        if PaperOrder.objects.filter(book_id=self.firm, client_id=new_id).exists():
            return self.create(order)
        self.cancel(old_id)
        return self.create(order)

    def fill(self, client_id: str, fill_id: str, *, quantity: Decimal, price: Decimal) -> Snapshot:
        return self._record(client_id, Fill(fill_id=fill_id, quantity=quantity, price=price))

    def disconnect(self) -> list[Snapshot]:
        _require_commit_boundary()
        updated: list[Snapshot] = []
        for ack in self.venue.disconnect():
            s = self.snapshot(ack.client_order_id)
            if s.state in LIVE and self.venue.matches(_wire(s)):
                updated.append(self._receipt(s, ack))
        return updated
