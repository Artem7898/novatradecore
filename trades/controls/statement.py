"""Normalize a complete, single-account SOL/USDC paper journal for reconciliation."""

from decimal import Context, Decimal, localcontext

from pydantic import TypeAdapter

from trades.controls.journal import Event, Fill, Snapshot, fold
from trades.controls.reconciliation import Amount, Record

_CASH = TypeAdapter(Amount)


def statement(events: list[Event], orders: dict[str, Snapshot], starting_cash: Decimal) -> list[Record]:
    """Report final order states, individual fills and settled inventory, starting with zero SOL.

    The journal determines ordering and fill terms. A stale projection or a partial
    history must not silently produce a different statement. Cash includes
    reservations, so the optional available balance is deliberately left unset.
    """
    cash = _CASH.validate_python(starting_cash)
    if cash < 0:
        raise ValueError("negative_starting_cash")
    if not events:
        raise ValueError("missing_account")
    book = events[0].book
    with localcontext(Context(prec=224)):
        replay, _ = fold(book, events)
        if replay != orders:
            raise ValueError("projection_mismatch")
        account = replay[events[0].client_id].request.owner
        rows: list[Record] = []
        for client_id, order in replay.items():
            request, terms = order.request, order.terms
            if (
                request.owner != account
                or request.venue != "paper"
                or terms.symbol != "SOL/USDC"
                or terms.multiplier != 1
                or terms.usd_fx != 1
            ):
                raise ValueError("unsupported_paper_book")
            rows.append(
                Record(
                    kind="order",
                    venue="paper",
                    account=account,
                    ref=client_id,
                    symbol=terms.symbol,
                    quantity=request.quantity,
                    price=request.price,
                    side=request.side,
                    status=order.state.upper(),
                    filled=order.filled,
                )
            )

        position = Decimal(0)
        for event in events:
            fill = event.data
            if not isinstance(fill, Fill):
                continue
            order = replay[event.client_id]
            gross = fill.price * fill.quantity
            fee = gross * order.terms.fee_bps / 10000
            direction = 1 if order.request.side == "BUY" else -1
            position += direction * fill.quantity
            cash -= direction * gross + fee
            rows.append(
                Record(
                    kind="fill",
                    venue="paper",
                    account=account,
                    ref=fill.fill_id,
                    symbol=order.terms.symbol,
                    order_id=event.client_id,
                    side=order.request.side,
                    price=fill.price,
                    quantity=fill.quantity,
                    fee=fee.normalize(),
                    fee_asset="USDC",
                )
            )
        rows.append(
            Record(
                kind="position", venue="paper", account=account, ref="SOL", symbol="SOL", quantity=position.normalize()
            )
        )
        rows.append(
            Record(kind="balance", venue="paper", account=account, ref="USDC", symbol="USDC", quantity=cash.normalize())
        )
        return rows
