"""Wire-format, exactness and event-specific checks for the ledger."""

import json
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from trades.schemas.ledger import Movement

_BASE = {
    "event_id": "slot:5/transfer-1",
    "asset": "SOL",
    "quantity": "2.100",
    "before": "3",
    "after": "5.100",
    "quote": "USD",
    "fx_usd": "1.0",
}
_WRAP = {"after": "0.900", "destination": "WSOL", "destination_before": "0", "destination_after": "2.100"}
_EXAMPLES: dict[str, dict[str, str]] = {
    "BUY": {"gross_quote": "320.00", "fee_quote": "0.01"},
    "SELL": {"gross_quote": "320", "after": "0.900"},
    "DEPOSIT": {"basis_usd": "0"},
    "WITHDRAW": {"after": "0.900"},
    "WRAP": _WRAP,
    "UNWRAP": {**_WRAP, "asset": "WSOL", "destination": "SOL"},
    "FUNDING": {"quantity": "0", "after": "3", "funding_quote": "-0.000000000000000001"},
    "FEE": {"quantity": "0", "after": "3", "fee_quote": "1"},
}


def _row(kind: str) -> dict[str, object]:
    return {**_BASE, **_EXAMPLES[kind], "kind": kind}


@pytest.mark.parametrize("kind", list(_EXAMPLES))
def test_every_event_round_trips_as_decimal_strings(kind: str) -> None:
    data = _row(kind)
    movement = Movement.model_validate(data)
    assert isinstance(movement.quantity, Decimal)
    assert isinstance(movement.basis_usd, Decimal)
    encoded = movement.model_dump_json()
    assert Movement.model_validate_json(encoded) == movement
    expected = {k: "0" for k in ("fee_quote", "gross_quote", "basis_usd", "funding_quote")}
    assert json.loads(encoded) == {**expected, **data}


@pytest.mark.parametrize("key", list(_BASE) + ["kind"])
def test_required_fields(key: str) -> None:
    data = _row("BUY")
    del data[key]
    with pytest.raises(ValidationError):
        Movement.model_validate(data)


@pytest.mark.parametrize(
    "value",
    [
        None,
        0,
        1,
        1.0,
        True,
        Decimal("2.1"),
        b"1",
        "1e2",
        "1E-7",
        "NaN",
        "sNaN",
        "inf",
        "1\n",
        " 1",
        "1 ",
        "1,000",
        "1_000",
        "1.",
        ".1",
        "-0",
        "-1",
        "+1",
        "001",
        "０",
        "١",
        "",
        "9" * 21,
        "0." + "0" * 19,
        "9" * 2000,
    ],
)
def test_bad_amount_formats(value: object) -> None:
    with pytest.raises(ValidationError):
        Movement.model_validate({**_row("BUY"), "quantity": value})


@pytest.mark.parametrize(
    "field",
    [
        "quantity",
        "before",
        "after",
        "gross_quote",
        "fx_usd",
        "fee_quote",
        "funding_quote",
        "basis_usd",
        "destination_before",
        "destination_after",
    ],
)
def test_no_numeric_json_amounts(field: str) -> None:
    data = _row("WRAP" if field.startswith("destination") else "BUY")
    data[field] = 1 if field in ("gross_quote", "quantity", "fx_usd") else 0
    with pytest.raises(ValidationError):
        Movement.model_validate_json(json.dumps(data))


def test_large_amounts_do_not_depend_on_decimal_context() -> None:
    upper = "9" * 20 + "." + "9" * 18
    lower = "0." + "0" * 17 + "1"
    with localcontext() as ctx:
        ctx.prec = 4
        m = Movement.model_validate(
            {**_row("BUY"), "quantity": lower, "gross_quote": upper, "quote": "USDC", "fx_usd": lower}
        )
        assert m.gross_quote == Decimal(upper)
        assert m.quantity == Decimal(lower)
        assert json.loads(m.model_dump_json())["quantity"] == lower
        assert json.loads(m.model_dump_json())["gross_quote"] == upper


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_id", ""),
        ("event_id", "x" * 129),
        ("event_id", "bad id"),
        ("event_id", "bad\x00"),
        ("asset", ""),
        ("asset", "A" * 65),
        ("asset", "SOL/USD"),
        ("asset", " SOL"),
        ("asset", 1),
        ("quote", ""),
        ("quote", "x" * 65),
        ("quote", "USD "),
        ("quote", True),
        ("kind", "buy"),
        ("kind", "TRANSFER"),
        ("kind", None),
        ("fee", "1"),
        ("fx_usd", "0"),
        ("fx_usd", "0.9999"),
        ("fx_usd", "-1"),
        ("before", "-1"),
        ("after", "-1"),
        ("fee_quote", "-0.1"),
    ],
)
def test_codes_bounds_and_extra_fields(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Movement.model_validate({**_row("BUY"), field: value})


def test_mint_case_and_maximum_lengths_are_preserved() -> None:
    mint = "So11111111111111111111111111111111111111112"
    m = Movement.model_validate(
        {**_row("FUNDING"), "event_id": "x" * 128, "asset": mint, "quote": "a" * 64, "funding_quote": "2"}
    )
    assert m.asset == mint and m.funding_quote == Decimal(2)


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("BUY", "quantity", "0"),
        ("SELL", "gross_quote", "0"),
        ("DEPOSIT", "gross_quote", "1"),
        ("WITHDRAW", "basis_usd", "0.1"),
        ("DEPOSIT", "basis_usd", "-1"),
        ("FEE", "quantity", "1"),
        ("FEE", "fee_quote", "0"),
        ("FUNDING", "quantity", "1"),
        ("FUNDING", "funding_quote", "0"),
        ("WITHDRAW", "funding_quote", "-0.01"),
        ("BUY", "funding_quote", "-0"),
        ("FUNDING", "funding_quote", "+1"),
        ("FUNDING", "funding_quote", "-1.0000000000000000000"),
        ("WRAP", "destination", "SOL"),
        ("WRAP", "asset", "USDC"),
        ("UNWRAP", "destination", "WSOL"),
        ("WRAP", "destination_before", None),
        ("UNWRAP", "destination_after", "-1"),
        ("BUY", "destination", None),
        ("FEE", "destination_before", "0"),
        ("SELL", "destination_after", None),
    ],
)
def test_reject_incompatible_values(kind: str, field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Movement.model_validate({**_row(kind), field: value})


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("DEPOSIT", "basis_usd"),
        ("BUY", "gross_quote"),
        ("FUNDING", "funding_quote"),
        ("FEE", "fee_quote"),
        ("WRAP", "destination"),
        ("WRAP", "destination_before"),
        ("UNWRAP", "destination_after"),
    ],
)
def test_required_event_fields(kind: str, field: str) -> None:
    data = _row(kind)
    del data[field]
    with pytest.raises(ValidationError):
        Movement.model_validate(data)


def test_only_ledger_checks_balance_arithmetic() -> None:
    m = Movement.model_validate({**_row("BUY"), "after": "7"})
    assert m.after == 7
