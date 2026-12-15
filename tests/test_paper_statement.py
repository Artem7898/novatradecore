"""End-to-end statement projection from the isolated paper OMS."""

from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path

import pytest

from trades.controls.journal import Created, digest, fold, read_events, verify
from trades.controls.sandbox import EXAMPLE, sandbox
from trades.controls.statement import statement

pytestmark = pytest.mark.django_db(transaction=True)


def test_fill_journal_drives_settled_cash_and_inventory(tmp_path: Path) -> None:
    desk = sandbox(tmp_path)
    first = EXAMPLE.client_id
    desk.create(EXAMPLE)
    desk.submit(first)
    desk.fill(first, "b1", quantity=D("0.5"), price=D("149"))
    desk.fill(first, "b2", quantity=D("1.5"), price=D("150"))
    desk.create(EXAMPLE.model_copy(update={"client_id": "sell", "side": "SELL", "quantity": D("1")}))
    desk.submit("sell")
    desk.fill("sell", "s1", quantity=D("0.4"), price=D("151"))
    desk.cancel("sell")
    events = list(read_events(desk.firm))
    orders = verify(desk.firm)
    with localcontext() as ctx:
        ctx.prec = 3
        rows = statement(events, dict(reversed(orders.items())), D(10000))
    assert rows == statement(events, orders, D(10000))
    assert all(row.account == EXAMPLE.owner and row.venue == "paper" for row in rows)
    assert [(row.ref, row.status, row.quantity, row.filled) for row in rows if row.kind == "order"] == [
        (first, "FILLED", D(2), D(2)),
        ("sell", "CANCELED", D(1), D("0.4")),
    ]
    fills = [row for row in rows if row.kind == "fill"]
    assert all(row.symbol == "SOL/USDC" and row.fee_asset == "USDC" for row in fills)
    assert [(row.ref, row.order_id, row.side, row.price, row.quantity, row.fee) for row in fills] == [
        ("b1", first, "BUY", D(149), D("0.5"), D("0.0745")),
        ("b2", first, "BUY", D(150), D("1.5"), D("0.225")),
        ("s1", "sell", "SELL", D(151), D("0.4"), D("0.0604")),
    ]
    assert [(row.kind, row.symbol, row.quantity) for row in rows[-2:]] == [
        ("position", "SOL", D("1.6")),
        ("balance", "USDC", D("9760.5401")),
    ]


def test_open_order_has_no_settled_effect_and_stale_input_fails(tmp_path: Path) -> None:
    desk = sandbox(tmp_path)
    desk.create(EXAMPLE)
    desk.submit(EXAMPLE.client_id)
    events = list(read_events(desk.firm))
    orders = verify(desk.firm)
    order, position, balance = statement(events, orders, D(10000))
    assert order.status == "ACKED" and order.filled == 0
    assert position.quantity == 0 and balance.quantity == 10000 and balance.available is None
    with pytest.raises(ValueError, match="projection_mismatch"):
        statement(events[:-1], orders, D(10000))
    with pytest.raises(ValueError, match="broken_sequence"):
        statement(events[1:], orders, D(10000))
    with pytest.raises(ValueError, match="missing_account"):
        statement([], {}, D(10000))
    for cash in (D(-1), D("NaN"), D("Infinity")):
        with pytest.raises(ValueError):
            statement(events, orders, cash)


@pytest.mark.parametrize("field", ["symbol", "usd_fx", "multiplier", "owner", "venue"])
def test_reject_unsupported_books(tmp_path: Path, field: str) -> None:
    desk = sandbox(tmp_path)
    desk.create(EXAMPLE)
    (first,) = read_events(desk.firm)
    data = first.data
    assert isinstance(data, Created)
    if field in {"owner", "venue"}:
        data = data.model_copy(update={"request": data.request.model_copy(update={field: "other"})})
    else:
        data = data.model_copy(
            update={"terms": data.terms.model_copy(update={field: "BTC/USDC" if field == "symbol" else D(2)})}
        )
    data = data.model_copy(update={"request": data.request.model_copy(update={"client_id": "second"})})
    second = first.model_copy(update={"sequence": 2, "previous": digest(first), "client_id": "second", "data": data})
    events = [first, second]
    orders, _ = fold(desk.firm, events)
    with pytest.raises(ValueError, match="unsupported_paper_book"):
        statement(events, orders, D(10000))
