"""Ledger constraints apply even when an ORM write skips application validation."""

from decimal import Decimal

import pytest
from django.db import DataError, IntegrityError, connection, transaction
from django.db.models.deletion import ProtectedError

from trades.models import LedgerBook, LedgerEntry, Position, PositionLot

pytestmark = pytest.mark.django_db


@pytest.fixture
def book() -> LedgerBook:
    return LedgerBook.objects.create(account="book-1", method=LedgerBook.Method.FIFO)


@pytest.fixture
def position(book: LedgerBook) -> Position:
    return Position.objects.create(book=book, asset="SOL")


def make_lot(position: Position) -> PositionLot:
    return PositionLot.objects.create(
        position=position, ordinal=1, origin="opening", quantity=Decimal("2"), cost=Decimal("0")
    )


def make_entry(book: LedgerBook, event_id: str = "opening", sequence: int = 1) -> LedgerEntry:
    return LedgerEntry.objects.create(
        book=book,
        event_id=event_id,
        sequence=sequence,
        payload={"quantity": "2.000000000000000001"},
        report={"difference": "0"},
    )


@pytest.mark.parametrize("method", ["FIFO", "LIFO", "AVERAGE"])
def test_method_choices_and_default_version(method: str) -> None:
    new_book = LedgerBook.objects.create(account="book-2", method=method)
    new_book.refresh_from_db()
    assert new_book.version == 1
    assert new_book.method == method
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerBook.objects.create(account=new_book.account, method=method, version=2)


@pytest.mark.parametrize(("method", "version"), [("OTHER", 1), ("FIFO", 0), ("LIFO", -1)])
def test_invalid_account_policy(method: str, version: int) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerBook.objects.create(account="book-1", method=method, version=version)


def test_position_defaults_and_signed_fields(position: Position) -> None:
    position.refresh_from_db()
    amounts = (position.quantity, position.cost, position.realized, position.fees, position.funding)
    assert all(isinstance(value, Decimal) and value == 0 for value in amounts)
    position.realized = Decimal("-2.5")
    position.funding = Decimal("-0.125")
    position.save(update_fields=["realized", "funding"])
    position.refresh_from_db()
    assert position.realized == Decimal("-2.5")
    assert position.funding == Decimal("-0.125")


@pytest.mark.parametrize("field", ["quantity", "cost", "fees"])
def test_nonnegative_position_values(position: Position, field: str) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Position.objects.filter(pk=position.pk).update(**{field: Decimal("-0.000000000000000001")})
    position.refresh_from_db()
    assert getattr(position, field) == Decimal("0")


@pytest.mark.parametrize("field", ["cost", "quantity", "fees", "realized", "funding"])
def test_position_precision_limit(position: Position, field: str) -> None:
    with pytest.raises((IntegrityError, DataError)), transaction.atomic():
        Position.objects.filter(pk=position.pk).update(**{field: Decimal("100000000000000000000")})


def test_position_and_lot_keys_are_scoped(position: Position) -> None:
    other = LedgerBook.objects.create(account="book-2", method=LedgerBook.Method.AVERAGE)
    second = Position.objects.create(book=other, asset=position.asset)
    with pytest.raises(IntegrityError), transaction.atomic():
        Position.objects.create(book=position.book, asset=position.asset)
    make_lot(position)
    make_lot(second)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_lot(position)
    assert PositionLot.objects.count() == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [("ordinal", -1), ("quantity", Decimal("0")), ("quantity", Decimal("-1")), ("cost", Decimal("-1"))],
)
def test_invalid_lot_values(position: Position, field: str, value: int | Decimal) -> None:
    lot = make_lot(position)
    with pytest.raises(IntegrityError), transaction.atomic():
        PositionLot.objects.filter(pk=lot.pk).update(**{field: value})
    lot.refresh_from_db()
    assert (lot.ordinal, lot.quantity, lot.cost) == (1, Decimal("2"), Decimal("0"))


@pytest.mark.parametrize(("event_id", "sequence"), [("opening", 2), ("another", 1), ("another", -1)])
def test_journal_key_and_order(book: LedgerBook, event_id: str, sequence: int) -> None:
    first = make_entry(book)
    other = LedgerBook.objects.create(account="book-2", method=LedgerBook.Method.LIFO)
    make_entry(other)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_entry(book, event_id, sequence)
    first.refresh_from_db()
    assert first.payload == {"quantity": "2.000000000000000001"}
    assert first.report == {"difference": "0"}
    assert first.created_at.tzinfo is not None
    assert LedgerEntry.objects.filter(book=book).count() == 1


def test_book_protects_positions_and_entries_and_lots_follow_position(position: Position) -> None:
    book = position.book
    lot = make_lot(position)
    with pytest.raises(ProtectedError):
        book.delete()
    # Only rows created in this isolated test database are used here.
    position.delete()
    assert not PositionLot.objects.filter(pk=lot.pk).exists()
    make_entry(book)
    with pytest.raises(ProtectedError):
        book.delete()
    assert LedgerBook.objects.filter(pk=book.pk).exists()


@pytest.mark.postgresql
@pytest.mark.parametrize("field", ["quantity", "cost", "fees", "realized", "funding"])
def test_postgresql_rejects_nonfinite_amounts(position: Position, field: str) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("Numeric NaN ordering is PostgreSQL-specific")
    rows: list[Position | PositionLot] = [position]
    if field in ("quantity", "cost"):
        rows.append(make_lot(position))
    for row in rows:
        table = connection.ops.quote_name(row._meta.db_table)
        column = connection.ops.quote_name(field)
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(f"UPDATE {table} SET {column} = 'NaN'::numeric WHERE id = %s", [row.pk])
