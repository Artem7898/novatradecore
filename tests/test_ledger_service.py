import json
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from trades.models import LedgerBook, LedgerEntry, Position, PositionLot
from trades.schemas.ledger import Movement
from trades.services.ledger import BalanceMismatch, mark, post

BATCH = Path(__file__).parent / "fixtures/ledger/book.json"
pytestmark = pytest.mark.django_db


def batch():
    return [Movement.model_validate(x) for x in json.loads(BATCH.read_text())]


@pytest.mark.parametrize(
    ("method", "basis", "gross_pnl"), [("FIFO", 50, "67.60"), ("LIFO", 98, "19.60"), ("AVERAGE", 66, "51.60")]
)
def test_sale_and_wrapping_with_depeg(method, basis, gross_pnl):
    entries = post("lab", method, batch())
    assert Decimal(entries[2]["released_basis_usd"]) == basis
    assert Decimal(entries[2]["realized_delta_usd"]) == Decimal(gross_pnl) - Decimal("0.98")
    assert all(x["replay"] for x in post("lab", method, batch()))
    assert LedgerEntry.objects.count() == 5
    states = [mark("lab", asset, Decimal("90")) for asset in ("SOL", "WSOL")]
    assert sum(Decimal(s["cost_usd"]) for s in states) == 198 - basis
    assert sum(Decimal(s["unrealized_usd"]) for s in states) == 180 - (198 - basis)
    assert Decimal(states[0]["realized_usd"]) == Decimal(gross_pnl) - Decimal("2.56")
    assert Decimal(states[0]["fees_usd"]) == Decimal("1.96")
    assert Decimal(states[0]["funding_usd"]) == Decimal("-0.60")


def test_withdrawals_and_wrap_conserve_basis_and_do_not_create_profit():
    post("lab", "FIFO", batch())
    changes = [
        dict(
            event_id="unwrap",
            asset="WSOL",
            kind="UNWRAP",
            quantity="1",
            before="1",
            after="0",
            destination="SOL",
            destination_before="1",
            destination_after="2",
        ),
        dict(event_id="out", asset="SOL", kind="WITHDRAW", quantity="2", before="2", after="0"),
        dict(event_id="network-fee", asset="SOL", kind="FEE", quantity="0", before="0", after="0", fee_quote="0.5"),
    ]
    report = post("lab", "FIFO", [Movement(**m, quote="USD", fx_usd="1") for m in changes])
    assert Decimal(report[1]["released_basis_usd"]) == 148
    assert Decimal(report[1]["realized_delta_usd"]) == 0 and Decimal(report[2]["realized_delta_usd"]) == Decimal("-0.5")
    assert not PositionLot.objects.exists()


def test_reconcile_failure_rolls_back_batch_and_reports_both_balances():
    rows = batch()
    rows[-1] = rows[-1].model_copy(update={"before": Decimal("2"), "after": Decimal("3")})
    with pytest.raises(BalanceMismatch) as error:
        post("lab", "FIFO", rows)
    assert [Decimal(x["difference"]) for x in error.value.differences] == [1, 2]
    assert not LedgerBook.objects.exists()


def test_corruption_method_and_replay_are_rejected():
    post("lab", "FIFO", batch())
    with pytest.raises(ValueError, match="ledger_conflict"):
        post("lab", "FIFO", [batch()[0].model_copy(update={"basis_usd": Decimal("12")})])
    with pytest.raises(ValueError, match="book_policy_mismatch"):
        post("lab", "LIFO", batch())
    Position.objects.filter(asset="SOL").update(cost=Decimal(1))
    with pytest.raises(ValueError, match="inconsistent_position"):
        mark("lab", "SOL", Decimal("90"))


def test_preview_and_apply_command(tmp_path):
    args = ["reconcile_book", str(BATCH), "--account", "lab", "--method", "FIFO"]
    assert not json.loads(call_command(*args, stdout=StringIO()))["applied"]
    assert not Position.objects.exists()
    assert json.loads(call_command(*args, "--apply", stdout=StringIO()))["applied"]
    invalid = tmp_path / "ledger-invalid.json"
    invalid.write_text('[{"amount":4.5}]')
    with pytest.raises(CommandError, match="invalid_ledger_input"):
        call_command("reconcile_book", str(invalid), *args[2:])
