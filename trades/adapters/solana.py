"""Read WSOL/USDC balance changes from saved Solana getTransaction results."""

import argparse
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal, Never, cast

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
_DECIMALS = {WSOL: 9, USDC: 6}
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_MAX_BYTES = 16 * 1024 * 1024


def _units(raw: int, decimals: int) -> str:
    whole, remainder = divmod(raw, 10**decimals)
    return f"{whole}.{remainder:0{decimals}d}"


@dataclass(frozen=True, slots=True)
class SolanaSwap:
    """Net movements from the fee payer's perspective, in signed atomic units."""

    signature: str
    slot: int
    owner: str
    counterparty: str
    wsol_delta: int
    usdc_delta: int

    @property
    def side(self) -> Literal["BUY", "SELL"]:
        return "BUY" if self.wsol_delta > 0 else "SELL"

    @property
    def price(self) -> Fraction:
        scale = 10 ** (_DECIMALS[WSOL] - _DECIMALS[USDC])
        return Fraction(abs(self.usdc_delta) * scale, abs(self.wsol_delta))

    def as_record(self) -> dict[str, object]:
        # Never round a fractional price to fit the API's numeric(20, 9).
        scaled = self.price * 10**9
        exact = scaled.denominator == 1 and scaled < 10**20
        return {
            "signature": self.signature,
            "slot": self.slot,
            "owner": self.owner,
            "counterparty": self.counterparty,
            "symbol": "WSOL/USDC",
            "side": self.side,
            "quantity": _units(abs(self.wsol_delta), _DECIMALS[WSOL]),
            "quote_usdc": _units(abs(self.usdc_delta), _DECIMALS[USDC]),
            "price": _units(scaled.numerator, 9) if exact else None,
            "price_ratio": str(self.price),
        }


def as_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected_object")
    return cast(dict[str, object], value)


def as_array(value: object, *, allow_empty: bool = False) -> list[object]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ValueError("invalid_array")
    return cast(list[object], value)


def validate_base58(value: object, size: int) -> str:
    """Check decoded length, including leading zero bytes. No signature verification."""
    if not isinstance(value, str) or not size <= len(value) <= 88:
        raise ValueError("invalid_base58")
    number = 0
    for char in value:
        digit = _BASE58.find(char)
        if digit < 0:
            raise ValueError("invalid_base58")
        number = number * 58 + digit
    zeros = len(value) - len(value.lstrip("1"))
    if zeros + (number.bit_length() + 7) // 8 != size:
        raise ValueError("invalid_base58")
    return value


def validate_signature(value: object) -> str:
    return validate_base58(value, 64)


def account_keys(message: dict[str, object], meta: dict[str, object]) -> list[str]:
    """Raw v0 messages omit lookup table addresses. jsonParsed already includes them."""
    keys = as_array(message.get("accountKeys"))
    if isinstance(keys[0], str):
        addresses = [validate_base58(key, 32) for key in keys]
        if meta.get("loadedAddresses") is not None:
            loaded = as_object(meta["loadedAddresses"])
            for group in ("writable", "readonly"):
                addresses.extend(validate_base58(key, 32) for key in as_array(loaded.get(group), allow_empty=True))
    else:
        if as_object(keys[0]).get("signer") is not True:
            raise ValueError("invalid_fee_payer")
        addresses = [validate_base58(as_object(key).get("pubkey"), 32) for key in keys]
    if len(addresses) > 256 or len(set(addresses)) != len(addresses):
        raise ValueError("invalid_account_keys")
    return addresses


def _balances(rows: object, key_count: int) -> dict[int, tuple[str, str, int]]:
    balances: dict[int, tuple[str, str, int]] = {}
    for item in as_array(rows):
        row = as_object(item)
        index = row.get("accountIndex")
        if type(index) is not int or not 0 < index < key_count or index in balances:
            raise ValueError("invalid_account_index")
        owner = validate_base58(row.get("owner"), 32)
        mint = row.get("mint")
        token = as_object(row.get("uiTokenAmount"))
        decimals, amount = token.get("decimals"), token.get("amount")
        if not isinstance(mint, str) or type(decimals) is not int or _DECIMALS.get(mint) != decimals:
            raise ValueError("unsupported_token")
        if not isinstance(amount, str) or not re.fullmatch(r"0|[1-9][0-9]{0,19}", amount) or int(amount) >= 2**64:
            raise ValueError("invalid_amount")
        balances[index] = (owner, mint, int(amount))
    return balances


def decode_transaction(result: object) -> SolanaSwap:
    """Decode one successful, balanced, two-party flow with existing SPL accounts."""
    record = as_object(result)
    slot = record.get("slot")
    if type(slot) is not int or not 0 <= slot < 2**64:
        raise ValueError("invalid_slot")
    meta = as_object(record.get("meta"))
    if "err" not in meta or meta["err"] is not None:
        raise ValueError("unsuccessful_transaction")
    tx = as_object(record.get("transaction"))
    signature = validate_signature(as_array(tx.get("signatures"))[0])
    keys = account_keys(as_object(tx.get("message")), meta)
    owner = keys[0]

    before = _balances(meta.get("preTokenBalances"), len(keys))
    after = _balances(meta.get("postTokenBalances"), len(keys))
    if before.keys() != after.keys():
        raise ValueError("unmatched_accounts")
    changes: dict[tuple[str, str], int] = {}
    for index, (wallet, mint, amount) in before.items():
        new_owner, new_mint, new_amount = after[index]
        if (wallet, mint) != (new_owner, new_mint):
            raise ValueError("account_changed")
        delta = new_amount - amount
        if delta:
            if (wallet, mint) in changes:
                raise ValueError("ambiguous_accounts")
            changes[wallet, mint] = delta

    base = changes.get((owner, WSOL), 0)
    quote = changes.get((owner, USDC), 0)
    others = {wallet for wallet, _ in changes if wallet != owner}
    if base * quote >= 0 or len(others) != 1:
        raise ValueError("unsupported_swap_shape")
    other = others.pop()
    if changes.get((other, WSOL)) != -base or changes.get((other, USDC)) != -quote:
        raise ValueError("unbalanced_swap")
    return SolanaSwap(signature, slot, owner, other, base, quote)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate_field")
    return fields


def reject_constant(_: str) -> Never:
    raise ValueError("invalid_json_number")


def main(argv: list[str] | None = None) -> int:
    """Replay a JSON array offline, counting a repeated signature only once."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON array of getTransaction results")
    args = parser.parse_args(argv)
    path: Path = args.input
    try:
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError
        records = as_array(
            json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
        )
        if len(records) > 10_000:
            raise ValueError
    except (OSError, ValueError, RecursionError):
        parser.error("expected a UTF-8 JSON array of 1 to 10,000 results with unique keys (up to 16 MiB)")

    swaps: dict[str, SolanaSwap] = {}
    rejected: list[dict[str, object]] = []
    duplicates = 0
    for index, record in enumerate(records):
        try:
            swap = decode_transaction(record)
        except ValueError as exc:
            rejected.append({"index": index, "reason": str(exc)})
            continue
        if swap.signature in swaps:
            if swaps[swap.signature] != swap:
                parser.error(f"conflicting transaction signature at index {index}")
            duplicates += 1
        else:
            swaps[swap.signature] = swap
    report = {
        "chain_verified": False,
        "reason": "not_verified",
        "processed": len(swaps),
        "duplicates": duplicates,
        "rejected": rejected,
        "swaps": [swap.as_record() for swap in swaps.values()],
    }
    print(json.dumps(report, indent=2))
    return 1 if rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
