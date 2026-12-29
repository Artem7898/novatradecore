"""Exact, immutable inputs to the movement ledger."""

import re
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, model_validator

_UNSIGNED = r"(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,18})?"
_SIGNED = rf"-?{_UNSIGNED}"
_ZERO = Decimal("0")
_DESTINATION_FIELDS = frozenset({"destination", "destination_before", "destination_after"})


def _money(value: object, *, signed: bool = False) -> Decimal:
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(_SIGNED if signed else _UNSIGNED, value):
        raise ValueError("Use plain decimal strings with up to 20 integer and 18 fractional digits")
    number = Decimal(value)
    if number.is_signed() and number.is_zero():
        raise ValueError("Negative zero is not a ledger amount")
    return number


def _funding(value: object) -> Decimal:
    return _money(value, signed=True)


def _serialize(value: Decimal) -> str:
    return format(value, "f")


def _absent(value: object) -> bool:
    return value is None


UnsignedAmount = Annotated[
    Decimal,
    BeforeValidator(_money, json_schema_input_type=Annotated[str, Field(pattern=rf"^{_UNSIGNED}$")]),
    PlainSerializer(_serialize, return_type=str, when_used="json"),
]
_Signed = Annotated[
    Decimal,
    BeforeValidator(_funding, json_schema_input_type=Annotated[str, Field(pattern=rf"^{_SIGNED}$")]),
    PlainSerializer(_serialize, return_type=str, when_used="json"),
]
_Code = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]


class Movement(BaseModel):
    """Validate one event. Arithmetic and continuity are checked by the ledger."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    event_id: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")
    asset: _Code
    kind: Literal["BUY", "SELL", "DEPOSIT", "WITHDRAW", "WRAP", "UNWRAP", "FUNDING", "FEE"]
    quantity: UnsignedAmount
    before: UnsignedAmount
    after: UnsignedAmount
    quote: _Code
    fx_usd: UnsignedAmount
    gross_quote: UnsignedAmount = _ZERO
    fee_quote: UnsignedAmount = _ZERO
    funding_quote: _Signed = _ZERO
    basis_usd: UnsignedAmount = _ZERO
    destination: _Code | None = Field(default=None, exclude_if=_absent)
    destination_before: UnsignedAmount | None = Field(default=None, exclude_if=_absent)
    destination_after: UnsignedAmount | None = Field(default=None, exclude_if=_absent)

    @model_validator(mode="after")
    def check_movement(self) -> Self:
        if not self.fx_usd or (self.quote.upper() == "USD" and self.fx_usd != 1):
            raise ValueError("fx_usd must be positive and must equal 1 for USD")
        if self.quantity.is_zero() != (self.kind in ("FUNDING", "FEE")):
            raise ValueError("quantity must be zero exactly for FUNDING and FEE")
        if bool(self.gross_quote) != (self.kind in ("BUY", "SELL")):
            raise ValueError("gross_quote must be positive exactly for BUY and SELL")
        if self.kind == "FEE" and not self.fee_quote:
            raise ValueError("FEE requires a positive fee_quote")
        if bool(self.funding_quote) != (self.kind == "FUNDING"):
            raise ValueError("funding_quote must be nonzero exactly for FUNDING")
        if self.kind == "DEPOSIT":
            if "basis_usd" not in self.model_fields_set:
                raise ValueError("DEPOSIT requires explicit basis_usd")
        elif self.basis_usd:
            raise ValueError("Only DEPOSIT may have nonzero basis_usd")
        if self.kind in ("WRAP", "UNWRAP"):
            expected = ("SOL", "WSOL") if self.kind == "WRAP" else ("WSOL", "SOL")
            if (self.asset, self.destination) != expected:
                raise ValueError("WRAP requires SOL to WSOL and UNWRAP requires WSOL to SOL")
            if self.destination_before is None or self.destination_after is None:
                raise ValueError("Both destination balances are required")
        elif _DESTINATION_FIELDS.intersection(self.model_fields_set):
            raise ValueError("Destination fields are reserved for WRAP and UNWRAP")
        return self
