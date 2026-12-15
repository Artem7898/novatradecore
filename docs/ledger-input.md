# Ledger movement input

[Movement](../trades/schemas/ledger.py) validates one event. The ledger checks
balance arithmetic, ordering and continuity across events. A valid event alone
does not prove that the balances agree.

## Validate a purchase

Run this example from the project root in the project environment.

```python
from decimal import Decimal

from trades.schemas.ledger import Movement

purchase = Movement.model_validate(
    {
        "event_id": "trade:107",
        "kind": "BUY",
        "asset": "SOL",
        "quantity": "1.250",
        "before": "0",
        "after": "1.250",
        "quote": "USDC",
        "fx_usd": "0.9998",
        "gross_quote": "125",
        "fee_quote": "0.10",
    }
)
assert purchase.quantity == Decimal("1.250")
wire = purchase.model_dump_json()
assert Movement.model_validate_json(wire) == purchase
```

## Required fields

| Field | Contract |
|---|---|
| `event_id` | 1–128 printable ASCII characters without whitespace |
| `kind` | One of the eight uppercase codes below |
| `asset` | Asset ticker or mint address, preserving case |
| `quantity` | Positive number of asset units, zero only for funding and fee events |
| `before`, `after` | Nonnegative asset balances in asset units |
| `quote` | Currency used for gross value, fees and funding |
| `fx_usd` | Positive USD value of one quote unit at the event. USD requires exactly 1. Supply a rate even for stablecoins. |

Asset and quote codes are 1–64 ASCII characters. Start with a letter or digit.
Subsequent characters can also be a period, underscore or hyphen. A code
passing the format check does not establish mint identity.

Supply every monetary amount as a string with 1–20 integer digits and up to
18 digits after the decimal point. Use ASCII digits, a leading zero for
fractions below one, and no redundant leading zeros. Only `funding_quote`
can have a minus sign. Negative zero, plus signs, whitespace, exponents,
non-finite values, JSON numbers, and additional fields are rejected.

The model keeps amounts as immutable Python `Decimal` values.
Use `model_dump_json()` or `model_dump(mode="json")` for plain decimal strings
without scientific notation. Python-mode output retains `Decimal` values.

## Event rules

The four monetary fields `gross_quote`, `fee_quote`, `funding_quote` and
`basis_usd` default to zero, subject to the rules below. A fee may accompany
any event. Enter its magnitude as a nonnegative amount in quote currency.

| Kind | Quantity | Additional requirements |
|---|---|---|
| `BUY` | Positive | Positive `gross_quote` before fees |
| `SELL` | Positive | Positive `gross_quote` before fees |
| `DEPOSIT` | Positive | Include the total `basis_usd` of the deposited quantity explicitly. Zero is allowed. |
| `WITHDRAW` | Positive | No additional required fields |
| `WRAP` | Positive | `asset` must be SOL and `destination` must be WSOL |
| `UNWRAP` | Positive | `asset` must be WSOL and `destination` must be SOL |
| `FUNDING` | Zero | A nonzero signed `funding_quote` |
| `FEE` | Zero | A positive `fee_quote` |

Only trades may carry nonzero gross value. Only deposits may carry nonzero
basis. Only funding events may carry nonzero funding. Both wrapping operations
require nonnegative `destination_before` and `destination_after` balances.
Omit all three destination fields for other events, including when empty.

## Wrap part of a SOL balance

```json
{
  "event_id": "wrap:108",
  "kind": "WRAP",
  "asset": "SOL",
  "quantity": "0.250",
  "before": "1.250",
  "after": "1.000",
  "destination": "WSOL",
  "destination_before": "0",
  "destination_after": "0.250",
  "quote": "USD",
  "fx_usd": "1"
}
```

Run `python -m pytest tests/test_ledger_schema.py --no-cov` to check the
wire format, precision boundaries and event-specific rules.
