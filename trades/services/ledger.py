"""Explicit, ordered, long-only books. Used by reconciliation and opt-in trade ingestion."""

from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, cast

from django.db import transaction

from trades.domain.lots import Lot, Method, acquire, consume, value
from trades.domain.postings_v1 import postings
from trades.models import JournalPosting, LedgerBook, LedgerEntry, Position, PositionLot, ShadowState
from trades.schemas.ledger import Movement
from trades.telemetry import balance_mismatch

_QUANTUM = Decimal("1e-18")
_ZERO = Decimal("0")


class BalanceMismatch(ValueError):
    def __init__(self, differences: list[dict[str, str]]) -> None:
        super().__init__("balance_mismatch")
        self.differences = differences


def _money(number: Decimal) -> Decimal:
    if not number.is_finite() or abs(number) >= 10**20:
        raise ValueError("out_of_range")
    return number.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)


def _lots(position: Position) -> tuple[Lot, ...]:
    items = tuple(
        Lot(x.origin, x.quantity, x.cost) for x in PositionLot.objects.filter(position=position).order_by("ordinal")
    )
    if (
        sum((x.quantity for x in items), _ZERO) != position.quantity
        or sum((x.cost for x in items), _ZERO) != position.cost
    ):
        raise ValueError("inconsistent_position")
    return items


def _store(position: Position, items: tuple[Lot, ...], expected: Decimal) -> None:
    position.quantity = _money(sum((x.quantity for x in items), _ZERO))
    position.cost = _money(sum((x.cost for x in items), _ZERO))
    if expected != position.quantity:
        raise ValueError("inconsistent_position")
    position.save()
    # Lots are a replaceable projection. Historical inputs and reports remain in LedgerEntry.
    PositionLot.objects.filter(position=position).delete()
    PositionLot.objects.bulk_create(
        [
            PositionLot(position=position, ordinal=i, origin=x.origin, quantity=x.quantity, cost=x.cost)
            for i, x in enumerate(items)
        ]
    )


def _differences(asset: str, before: Decimal, after: Decimal, actual: Decimal, delta: Decimal) -> list[dict[str, str]]:
    return [
        {
            "asset": asset,
            "reason": label,
            "expected": format(expected, "f"),
            "reported": format(reported, "f"),
            "difference": format(reported - expected, "f"),
        }
        for label, expected, reported in (
            ("opening_balance", actual, before),
            ("closing_balance", actual + delta, after),
        )
        if reported != expected
    ]


def _apply(book: LedgerBook, m: Movement) -> dict[str, Any]:
    method = cast(Method, book.method)
    pos, _ = Position.objects.get_or_create(book=book, asset=m.asset)
    current = _lots(pos)
    delta = m.quantity if m.kind in ("BUY", "DEPOSIT") else -m.quantity
    diffs = _differences(m.asset, m.before, m.after, pos.quantity, delta)
    other = None
    if m.destination is not None:
        if m.destination_before is None or m.destination_after is None:
            raise ValueError("missing_destination_balance")
        other, _ = Position.objects.get_or_create(book=book, asset=m.destination)
        diffs += _differences(m.destination, m.destination_before, m.destination_after, other.quantity, m.quantity)
    if diffs:
        balance_mismatch()
        raise BalanceMismatch(diffs)
    gross = _money(m.gross_quote * m.fx_usd)
    fees = _money(m.fee_quote * m.fx_usd)
    funding = _money(m.funding_quote * m.fx_usd)
    realized = funding - fees
    disposed = _ZERO
    if m.kind in ("BUY", "DEPOSIT"):
        cost = gross if m.kind == "BUY" else m.basis_usd
        current = acquire(current, Lot(m.event_id, m.quantity, cost), method)
    elif m.quantity:
        current, disposed = consume(current, m.quantity, method)
        if m.kind == "SELL":
            realized += gross - disposed
        if other is not None and m.destination_after is not None:
            dest = acquire(_lots(other), Lot(m.event_id, m.quantity, disposed), method)
            _store(other, dest, m.destination_after)
    pos.funding = _money(pos.funding + funding)
    pos.fees = _money(pos.fees + fees)
    pos.realized = _money(pos.realized + realized)
    _store(pos, current, m.after)
    return {
        "event_id": m.event_id,
        "asset": m.asset,
        "method": book.method,
        "version": book.version,
        "gross_usd": format(gross, "f"),
        "fees_usd": format(fees, "f"),
        "funding_usd": format(funding, "f"),
        "released_basis_usd": format(disposed, "f"),
        "position_cost_usd": format(pos.cost, "f"),
        "realized_delta_usd": format(realized, "f"),
        "realized_usd": format(pos.realized, "f"),
        "closing_quantity": format(pos.quantity, "f"),
        "differences": [],
    }


@transaction.atomic
def post(
    account: str, method: Method, movements: list[Movement], *, from_ingestion: bool = False
) -> list[dict[str, Any]]:
    """An ordered atomic batch. Replayed keys never change a book's positions."""
    if not account or len(account) > 100 or method not in ("FIFO", "LIFO", "AVERAGE") or not 1 <= len(movements) <= 500:
        raise ValueError("invalid_book_or_batch")
    book, _ = LedgerBook.objects.select_for_update().get_or_create(account=account, defaults={"method": method})
    if book.method != method or book.version != 1:
        raise ValueError("book_policy_mismatch")
    if not from_ingestion and ShadowState.objects.filter(book=book).exists():
        raise ValueError("book_managed_by_ingestion")
    entries = LedgerEntry.objects.filter(book=book)
    last = entries.order_by("-sequence").first()
    seq = 0 if last is None else last.sequence
    reports: list[dict[str, Any]] = []
    with localcontext() as ctx:
        ctx.prec = 90
        ctx.rounding = ROUND_HALF_EVEN
        for movement in movements:
            payload = movement.model_dump(mode="json")
            prior = entries.filter(event_id=movement.event_id).first()
            if prior is not None:
                if Movement.model_validate(prior.payload) != movement:
                    raise ValueError("ledger_conflict")
                reports.append({**prior.report, "replay": True})
                continue
            seq += 1
            result = _apply(book, movement)
            result["sequence"] = seq
            entry = LedgerEntry.objects.create(
                book=book, event_id=movement.event_id, sequence=seq, payload=payload, report=result
            )
            JournalPosting.objects.bulk_create(
                [
                    JournalPosting(
                        entry=entry, line=line, debit=pair.debit, credit=pair.credit, amount_usd=pair.amount_usd
                    )
                    for line, pair in enumerate(postings(payload, result), start=1)
                ]
            )
            reports.append({**result, "replay": False})
    return reports


@transaction.atomic
def mark(account: str, asset: str, mark_usd: Decimal) -> dict[str, str]:
    with localcontext() as ctx:
        ctx.prec = 90
        book = LedgerBook.objects.select_for_update().get(account=account)
        pos = Position.objects.get(book=book, asset=asset)
        unrealized = value(_lots(pos), mark_usd)
        return {
            "asset": asset,
            "quantity": format(pos.quantity, "f"),
            "cost_usd": format(pos.cost, "f"),
            "unrealized_usd": format(unrealized, "f"),
            "realized_usd": format(pos.realized, "f"),
            "fees_usd": format(pos.fees, "f"),
            "funding_usd": format(pos.funding, "f"),
        }
