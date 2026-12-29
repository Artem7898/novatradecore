"""Optional execution data. The client never chooses a book or a risk policy."""

import json
from pathlib import Path
from typing import Annotated, Self

from django.core.exceptions import ImproperlyConfigured
from pydantic import BaseModel, ConfigDict, Field, model_validator

from trades.adapters.solana import unique_fields
from trades.domain.lots import Method
from trades.schemas.ledger import UnsignedAmount
from trades.schemas.requests import TradeSchemaIn
from trades.services.risk_v2 import ExecutionContext, Limits, Revision, check_history


class FillContext(ExecutionContext):
    before: UnsignedAmount
    after: UnsignedAmount
    fee_quote: UnsignedAmount


class AccountedTrade(TradeSchemaIn):
    fill: FillContext


class BookRoute(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    tenant: str = Field(pattern=r"^\S{1,128}$")
    account: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    method: Method


class FillPolicy(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    exchanges: dict[Annotated[str, Field(pattern=r"^\S{1,50}$")], BookRoute] = Field(min_length=1)
    limits: Limits
    history: list[Revision]

    @model_validator(mode="after")
    def validate_routes(self) -> Self:
        check_history(self.limits, self.history)
        if len({route.account for route in self.exchanges.values()}) != len(self.exchanges):
            raise ValueError("dedicated_book_required")
        return self


def load_fill_policy(filename: str | None) -> FillPolicy | None:
    if filename is None:
        return None
    try:
        with Path(filename).open("rb") as stream:
            data = stream.read(4_194_305)
        if len(data) > 4_194_304:
            raise ValueError("oversize")
        return FillPolicy.model_validate(json.loads(data, object_pairs_hook=unique_fields))
    except (OSError, ValueError, RecursionError):
        raise ImproperlyConfigured("Invalid NOVA_FILL_POLICY_FILE") from None
