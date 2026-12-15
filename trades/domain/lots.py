"""Long-only USD cost basis. Callers supply lots in acquisition order."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
from typing import Literal

Method = Literal["FIFO", "LIFO", "AVERAGE"]
_ZERO = Decimal(0)
_UNIT = Decimal("1e-18")
# A product of two numeric(38, 18) inputs fits in 76 digits. Guard digits
# distinguish a non-tie from the nearest half-unit after proportional division.
_CONTEXT = Context(prec=100, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])


def _validate(number: object, field: str) -> None:
    if not isinstance(number, Decimal) or not number.is_finite():
        raise ValueError(f"invalid_{field}")
    exponent = number.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or exponent < -18
        or number.adjusted() >= 20
        or number < 0
        or (field == "quantity" and not number)
    ):
        raise ValueError(f"invalid_{field}")


@dataclass(frozen=True)
class Lot:
    """Remaining quantity and total USD basis, not a per-unit price."""

    origin: str
    quantity: Decimal
    cost: Decimal

    def __post_init__(self) -> None:
        if type(self.origin) is not str or not self.origin.strip():
            raise ValueError("invalid_origin")
        _validate(self.quantity, "quantity")
        _validate(self.cost, "cost")


def _totals(lots: tuple[Lot, ...]) -> tuple[Decimal, Decimal]:
    quantity, cost = _ZERO, _ZERO
    for lot in lots:
        if type(lot) is not Lot:
            raise ValueError("invalid_lot")
        quantity += lot.quantity
        cost += lot.cost
    return quantity, cost


def _pool(lots: tuple[Lot, ...], method: Method) -> tuple[Lot, ...]:
    if method not in ("FIFO", "LIFO", "AVERAGE"):
        raise ValueError("invalid_method")
    if method == "AVERAGE" and len(lots) > 1:
        return (Lot(lots[0].origin, *_totals(lots)),)
    return lots


def acquire(lots: tuple[Lot, ...], lot: Lot, method: Method) -> tuple[Lot, ...]:
    """Append a purchase or combine the basis into a moving-average pool."""
    with localcontext(_CONTEXT):
        combined = (*lots, lot)
        quantity, cost = _totals(combined)
        # Reject an unrepresentable position consistently for all three methods.
        _validate(quantity, "quantity")
        _validate(cost, "cost")
        return _pool(combined, method)


def consume(lots: tuple[Lot, ...], quantity: Decimal, method: Method) -> tuple[tuple[Lot, ...], Decimal]:
    """Return the remaining lots in chronological order and the total USD basis released."""
    with localcontext(_CONTEXT):
        _validate(quantity, "quantity")
        available, cost = _totals(lots)
        ordered = _pool(lots, method)
        if quantity > available:
            raise ValueError("insufficient_quantity")

        pending = list(ordered if method == "LIFO" else reversed(ordered))
        remaining, released = quantity, _ZERO
        while remaining:
            lot = pending.pop()
            if remaining >= lot.quantity:
                remaining -= lot.quantity
                released += lot.cost
            else:
                # Round once, then keep the exact complement for the final sale.
                portion = (lot.cost * remaining / lot.quantity).quantize(_UNIT)
                pending.append(Lot(lot.origin, lot.quantity - remaining, lot.cost - portion))
                released += portion
                break

        result = tuple(pending if method == "LIFO" else reversed(pending))
        if _totals(result) != (available - quantity, cost - released):
            raise ArithmeticError("lot_conservation_failed")
        return result, released.quantize(_UNIT)


def value(lots: tuple[Lot, ...], mark_usd: Decimal) -> Decimal:
    """Unrealized USD P&L at an explicit per-unit mark. Round the aggregate market value once."""
    with localcontext(_CONTEXT):
        _validate(mark_usd, "mark_usd")
        quantity, cost = _totals(lots)
        return (quantity * mark_usd).quantize(_UNIT) - cost
