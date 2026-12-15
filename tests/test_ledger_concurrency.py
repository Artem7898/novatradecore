"""PostgreSQL replay guarantees across real transactions and NUMERIC round trips."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import connection

from trades.models import LedgerBook, LedgerEntry, Position, PositionLot
from trades.schemas.ledger import Movement
from trades.services.ledger import post

pytestmark = [
    pytest.mark.postgresql,
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL row locks and NUMERIC(38,18)"),
]

_ACCOUNT = "replay-book"


def _purchase(quantity: str = "2", gross: str = "100") -> Movement:
    return Movement.model_validate(
        {
            "event_id": "buy-1",
            "asset": "ETH",
            "kind": "BUY",
            "quantity": quantity,
            "before": "0",
            "after": quantity,
            "quote": "USDC",
            "fx_usd": "0.99",
            "gross_quote": gross,
            "fee_quote": "0.01",
        }
    )


@pytest.mark.parametrize("existing_book", [True, False], ids=["locked-book", "first-post"])
def test_simultaneous_replay_posts_once(existing_book: bool) -> None:
    if existing_book:
        LedgerBook.objects.create(account=_ACCOUNT, method="FIFO")
    movement = _purchase()
    ready = Barrier(2, timeout=10)

    def worker() -> dict[str, object]:
        try:
            # Establish both thread-local sessions before racing the atomic posts.
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout = '15s'")
            ready.wait()
            (report,) = post(_ACCOUNT, "FIFO", [movement])
            return report
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker) for _ in range(2)]
        reports = [future.result(timeout=30) for future in futures]

    book = LedgerBook.objects.get(account=_ACCOUNT)
    entry = LedgerEntry.objects.get(book=book)
    assert entry.event_id == movement.event_id
    assert entry.sequence == 1
    assert {report["replay"] for report in reports} == {False, True}
    for report in reports:
        assert report == {**entry.report, "replay": report["replay"]}
    position = Position.objects.get(book=book)
    lot = PositionLot.objects.get(position=position)
    assert lot.origin == movement.event_id
    assert position.quantity == lot.quantity == Decimal("2")
    assert position.cost == lot.cost == Decimal("99")
    assert position.fees == Decimal("0.0099")
    assert position.realized == Decimal("-0.0099")


def test_same_event_id_with_different_payload_preserves_original() -> None:
    original = _purchase()
    (first,) = post(_ACCOUNT, "FIFO", [original])
    with pytest.raises(ValueError, match="^ledger_conflict$"):
        post(_ACCOUNT, "FIFO", [_purchase(gross="100.000000000000000001")])

    entry = LedgerEntry.objects.get(book__account=_ACCOUNT)
    assert entry.payload == original.model_dump(mode="json")
    assert entry.report == {key: value for key, value in first.items() if key != "replay"}
    assert post(_ACCOUNT, "FIFO", [original]) == [{**first, "replay": True}]
    assert Position.objects.get(book=entry.book).cost == Decimal("99")


def test_quantity_and_cost_preserve_eighteen_fractional_digits() -> None:
    quantity = "12345678901234567890.123456789012345678"
    gross = "100.000000000000000001"
    cost = "99.000000000000000001"
    (report,) = post(_ACCOUNT, "FIFO", [_purchase(quantity, gross)])

    entry = LedgerEntry.objects.get(book__account=_ACCOUNT)
    position = Position.objects.get(book=entry.book)
    lot = PositionLot.objects.get(position=position)
    assert position.quantity == lot.quantity == Decimal(quantity)
    assert position.cost == lot.cost == Decimal(cost)
    assert entry.payload["quantity"] == entry.report["closing_quantity"] == quantity
    assert entry.payload["gross_quote"] == gross
    assert entry.report["gross_usd"] == entry.report["position_cost_usd"] == cost
    restored = Movement.model_validate(entry.payload)
    assert post(_ACCOUNT, "FIFO", [restored]) == [{**report, "replay": True}]
