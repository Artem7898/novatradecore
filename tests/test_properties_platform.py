"""Financial contracts, reproducible ledger postings and a real PostgreSQL rollback."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_DOWN, Decimal, Inexact, localcontext
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.db import OperationalError, connection, transaction
from hypothesis import given, settings
from hypothesis import strategies as st

from scripts import benchmark_replay
from trades.domain.lots import Lot, Method, consume, value
from trades.management.commands.reconcile_book import Command
from trades.models import LedgerEntry, Position
from trades.schemas.ledger import Movement
from trades.services.ledger import mark, post

_METHODS: tuple[Method, ...] = ("FIFO", "LIFO", "AVERAGE")
_MAX = 10**38 - 1


def _units(n: int) -> Decimal:
    # Construct exact 18-place amounts independently of the ambient decimal context.
    return Decimal(f"{n}e-18")


@given(
    quantity=st.integers(1, _MAX),
    cost=st.integers(0, _MAX),
    price=st.integers(0, _MAX),
    numerator=st.integers(1, _MAX),
    method=st.sampled_from(_METHODS),
)
def test_fraction_oracle_for_mark_and_partial_basis(
    quantity: int, cost: int, price: int, numerator: int, method: Method
) -> None:
    take = 1 + (numerator - 1) % quantity
    # round(Fraction) uses ties-to-even in exact integer arithmetic.
    expected_basis = round(Fraction(cost * take, quantity))
    expected_pnl = round(Fraction(quantity * price, 10**18)) - cost
    original = (Lot("buy", _units(quantity), _units(cost)),)
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = ROUND_DOWN
        ctx.traps[Inexact] = True
        remaining, released = consume(original, _units(take), method)
        assert released == _units(expected_basis)
        assert value(original, _units(price)) == _units(expected_pnl)
        if take == quantity:
            assert remaining == ()
        else:
            assert remaining == (Lot("buy", _units(quantity - take), _units(cost - expected_basis)),)


def _event(key: str, before: int, after: int, gross: int) -> Movement:
    return Movement.model_validate(
        {
            "event_id": key,
            "kind": "BUY" if after > before else "SELL",
            "asset": "SOL",
            "before": str(before),
            "after": str(after),
            "quantity": str(abs(after - before)),
            "gross_quote": str(gross),
            "fee_quote": "0.01",
            "quote": "USDC",
            "fx_usd": "0.97",
        }
    )


@pytest.mark.django_db
@settings(max_examples=12, deadline=None)
@given(
    method=st.sampled_from(_METHODS),
    amounts=st.tuples(*(st.integers(1, 10_000) for _ in range(4))),
    remaining=st.integers(1, 7),
    split=st.integers(1, 3),
)
def test_batch_boundaries_and_retries_do_not_change_ledger(
    method: Method, amounts: tuple[int, int, int, int], remaining: int, split: int
) -> None:
    a, b, c, d = amounts
    rows = [
        _event("a", 0, 4, a),
        _event("b", 4, 8, b),
        _event("c", 8, remaining, c),
        _event("d", remaining, 0, d),
    ]
    # pytest-django gives the whole property one transaction. Isolate every draw.
    with transaction.atomic():
        reference = post("whole", method, rows)
        restored = [Movement.model_validate_json(row.model_dump_json()) for row in rows]
        start = post("chunks", method, restored[:split])
        retry = post("chunks", method, restored[:split])
        assert retry == [{**row, "replay": True} for row in start]
        assert start + post("chunks", method, restored[split:]) == reference
        assert LedgerEntry.objects.filter(book__account="chunks").count() == 4
        final = mark("chunks", "SOL", Decimal(1))
        assert final == mark("whole", "SOL", Decimal(1))
        assert Decimal(final["quantity"]) == Decimal(final["cost_usd"]) == 0
        assert Decimal(final["realized_usd"]) == (Decimal(c + d - a - b) - Decimal("0.04")) * Decimal("0.97")
        transaction.set_rollback(True)


@given(
    amount=st.integers(1, 10**20 - 1),
    field=st.sampled_from(("quantity", "gross_quote", "before", "after", "fx_usd", "fee_quote")),
    mistake=st.sampled_from(("truncated", "duplicate", "json_number", "exponent", "too_many_places")),
)
def test_ledger_json_contract_rejects_malformed_batch(amount: int, field: str, mistake: str) -> None:
    valid = _event("buy", 0, 1, amount).model_dump(mode="json")
    payload = json.dumps([valid])
    if mistake == "truncated":
        payload = payload[:-1]
    elif mistake == "duplicate":
        payload = payload[:-2] + f',"{field}":"{valid[field]}"}}]'
    else:
        invalid = {"json_number": amount, "exponent": f"{amount}e0", "too_many_places": f"{amount}.0000000000000000001"}
        valid[field] = invalid[mistake]
        payload = json.dumps([valid])
    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "batch.json"
        path.write_text(payload, encoding="utf-8")
        with pytest.raises(CommandError, match="^invalid_ledger_input$"):
            Command().handle(file=path, account="contract", method="FIFO", apply=True)


@pytest.mark.django_db(transaction=True)
@pytest.mark.postgresql
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL row locks")
def test_database_lock_timeout_rolls_back_prior_writes_and_allows_clean_retry() -> None:
    account = "timeout"
    post(account, "FIFO", [_event("opening", 0, 4, 100)])
    book = Position.objects.get(book__account=account).book
    destination = Position.objects.create(book=book, asset="WSOL")
    wrap = Movement.model_validate(
        {
            "event_id": "wrap",
            "kind": "WRAP",
            "asset": "SOL",
            "quantity": "2",
            "before": "8",
            "after": "6",
            "destination": "WSOL",
            "destination_before": "0",
            "destination_after": "2",
            "quote": "USD",
            "fx_usd": "1",
        }
    )
    rows = [_event("second", 4, 8, 55), wrap]

    def worker() -> None:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '150ms'")
                post(account, "FIFO", rows)
        finally:
            connection.close()

    # Only the second movement touches WSOL. Hold its row in a separate session
    # so the server itself aborts the batch after the first movement was posted.
    before = {asset: mark(account, asset, Decimal(12)) for asset in ("SOL", "WSOL")}
    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        Position.objects.select_for_update().get(pk=destination.pk)
        with pytest.raises(OperationalError) as exc:
            pool.submit(worker).result(timeout=10)
        assert getattr(exc.value.__cause__, "sqlstate", None) == "55P03"
    assert LedgerEntry.objects.filter(book=book).count() == 1
    assert {asset: mark(account, asset, Decimal(12)) for asset in before} == before
    reports = post(account, "FIFO", rows)
    assert [row["sequence"] for row in reports] == [2, 3]
    assert post(account, "FIFO", rows) == [{**row, "replay": True} for row in reports]
    assert LedgerEntry.objects.filter(book=book).count() == 3


@pytest.mark.parametrize(("limit", "exit_code"), [("20", 0), ("19", 1)])
def test_offline_replay_regression_gate(limit: str, exit_code: int, capsys: pytest.CaptureFixture[str]) -> None:
    # Exercise the real workload. Control the clock so that a busy runner does
    # not decide the test result. Run the standalone command for real timings.
    times = [0, 10_000_000, 20_000_000, 40_000_000, 50_000_000, 65_000_000]
    with patch.object(benchmark_replay, "perf_counter_ns", side_effect=times):
        assert benchmark_replay.main(["--rounds", "3", "--max-p95-ms", limit]) == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["batch_median_ms"] == 15 and report["batch_p95_ms"] == 20
    assert report["passed"] is (exit_code == 0)
    assert report["solana_transactions"] == 11 and report["uniswap_batches"] == 2
