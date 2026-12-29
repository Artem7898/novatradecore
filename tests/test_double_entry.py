"""Double-entry under replay, invalid batches, migration and transactional ingestion."""

import json
from decimal import Decimal as D
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from trades.models import FillRecord, JournalPosting, LedgerBook, LedgerEntry, Position, Trade
from trades.schemas.fills import AccountedTrade, FillPolicy
from trades.schemas.ledger import Movement
from trades.services.double_entry import trial_balance
from trades.services.ingest_trade import IngestTradeService
from trades.services.ledger import BalanceMismatch, post

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.django_db


def batch():
    return [Movement.model_validate(row) for row in json.loads((ROOT / "tests/fixtures/ledger/book.json").read_text())]


def pairs(event_id):
    return list(JournalPosting.objects.filter(entry__event_id=event_id).values_list("debit", "credit", "amount_usd"))


@pytest.mark.parametrize("method", ["FIFO", "LIFO", "AVERAGE"])
def test_cash_inventory_fees_gain_and_replay(method):
    results = post("lab", method, batch())
    assert pairs("buy") == [
        ("inventory:SOL", "settlement:USDC", D(98)),
        ("expense:fees:SOL", "settlement:USDC", D("0.98")),
    ]
    basis = D(results[2]["released_basis_usd"])
    assert pairs("sell") == [
        ("settlement:USDC", "inventory:SOL", basis),
        ("settlement:USDC", "income:sale:SOL", D("117.60") - basis),
        ("expense:fees:SOL", "settlement:USDC", D("0.98")),
    ]
    assert pairs("wrap") == [("inventory:WSOL", "inventory:SOL", D(results[3]["released_basis_usd"]))]
    assert pairs("fund") == [("expense:funding:SOL", "settlement:USD", D("0.60"))]
    report = trial_balance("lab")
    assert report["reconciled"] and report["balanced"] and report["differences"] == []
    assert report["movements"] == 5 and report["postings"] == 8
    assert D(report["debit_usd"]) == D(report["credit_usd"]) == D("318.16") + D(results[3]["released_basis_usd"])
    assert D(report["accounts"]["settlement:USDC"]["balance_usd"]) == D("17.64")
    assert all(row["replay"] for row in post("lab", method, batch()))
    assert json.loads(call_command("trial_balance", account="lab", stdout=StringIO())) == report


def test_disposal_loss_fee_funding_and_transfer():
    deposit = batch()[0]
    rows = [
        dict(event_id="sell", asset="SOL", kind="SELL", quantity="1", before="2", after="1", gross_quote="42"),
        dict(event_id="fund", asset="SOL", kind="FUNDING", quantity="0", before="1", after="1", funding_quote="3"),
        dict(event_id="fee", asset="SOL", kind="FEE", quantity="0", before="1", after="1", fee_quote="0.5"),
        dict(event_id="out", asset="SOL", kind="WITHDRAW", quantity="1", before="1", after="0"),
    ]
    post("lab", "FIFO", [deposit, *(Movement(**row, quote="USD", fx_usd="1") for row in rows)])
    assert pairs("sell") == [
        ("settlement:USD", "inventory:SOL", D(42)),
        ("expense:sale:SOL", "inventory:SOL", D(8)),
    ]
    assert pairs("fund") == [("settlement:USD", "income:funding:SOL", D(3))]
    assert pairs("fee") == [("expense:fees:SOL", "settlement:USD", D("0.5"))]
    assert pairs("out") == [("capital:SOL", "inventory:SOL", D(50))]
    assert trial_balance("lab")["reconciled"]
    assert Position.objects.get().realized == D("-5.5")


def test_zero_basis_and_rollback():
    deposit = batch()[0].model_copy(update={"basis_usd": D(0)})
    with pytest.raises(BalanceMismatch):
        post("lab", "FIFO", [batch()[0], batch()[2]])
    assert not JournalPosting.objects.exists()
    post("lab", "FIFO", [deposit])
    result = trial_balance("lab")
    assert result["postings"] == 0 and result["movements"] == 1 and result["reconciled"]


def test_reconcile_catches_balanced_but_unexpected_posting_and_position_drift():
    with pytest.raises(CommandError, match="unknown_book"):
        call_command("trial_balance", account="missing")
    post("lab", "FIFO", [batch()[0]])
    entry = LedgerEntry.objects.get()
    for line, debit, credit, amount in [(1, "a", "b", 1), (2, "a", "a", 1), (2, "a", "b", 0)]:
        with pytest.raises(IntegrityError), transaction.atomic():
            JournalPosting.objects.create(entry=entry, line=line, debit=debit, credit=credit, amount_usd=D(amount))
    JournalPosting.objects.create(entry=entry, line=2, debit="a", credit="b", amount_usd=D(1))
    Position.objects.update(cost=1)
    report = trial_balance("lab")
    assert report["balanced"] and not report["reconciled"]
    assert report["differences"] == ["postings:1", "cost:SOL"]
    with pytest.raises(CommandError, match="postings:1"):
        call_command("trial_balance", account="lab")


def test_accounted_fill_creates_journal_atomically(settings, trade_payload):
    risk = ROOT / "infra/risk"
    settings.NOVA_FILL_POLICY = FillPolicy.model_validate(
        {
            "exchanges": {trade_payload["exchange_id"]: {"tenant": "desk", "account": "spot", "method": "FIFO"}},
            "limits": json.loads((risk / "limits-v2.0.0.json").read_text()),
            "history": json.loads((risk / "revisions.json").read_text()),
        }
    )
    data = AccountedTrade.model_validate(
        {
            **trade_payload,
            "price": "150",
            "quantity": "2",
            "fill": {
                "timestamp_s": 100,
                "fx_timestamp_s": 100,
                "fx_source": "test",
                "fx_usd": "1",
                "equity_before_usd": "10000",
                "equity_after_usd": "9999",
                "before": "0",
                "after": "2",
                "fee_quote": "1",
            },
        }
    )
    service = IngestTradeService()
    with (
        patch.object(JournalPosting.objects, "bulk_create", side_effect=IntegrityError("journal unavailable")),
        pytest.raises(IntegrityError),
        transaction.atomic(),
    ):
        service.persist(data)
    assert not Trade.objects.exists() and not LedgerBook.objects.exists()
    trade, created = service.persist(data)
    assert created and not service.persist(data)[1]
    assert FillRecord.objects.get().entry.postings.count() == JournalPosting.objects.count() == 2
    assert pairs(f"trade:{trade.pk}")[0][2] == D(300)
    assert trial_balance("spot")["reconciled"]


@pytest.mark.postgresql
def test_pg_journal_is_append_only():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL journal guards")
    post("lab", "FIFO", [batch()[0]])
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        JournalPosting.objects.update(amount_usd=1)
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        JournalPosting.objects.all().delete()
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        LedgerEntry.objects.update(payload={})


@pytest.mark.django_db(transaction=True)
def test_rebuilding_from_historical_ledger_preserves_journal():
    post("lab", "FIFO", batch())
    expected = trial_balance("lab")
    try:
        MigrationExecutor(connection).migrate([("trades", "0011_fill_processing")])
        assert LedgerEntry.objects.count() == 5
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes("trades"))
    assert trial_balance("lab") == expected
