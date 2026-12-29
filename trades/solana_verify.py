"""Reconcile recorded swaps offline or verify individual supported invocations with mainnet RPC."""

import argparse
import json
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path
from typing import Any

from trades.adapters import jupiter, meteora, orca, raydium
from trades.adapters.solana import as_array, as_object, reject_constant, unique_fields
from trades.adapters.solana_instructions import instructions
from trades.adapters.solana_rpc import FinalityError, MissingStatusError, fetch_finalized

_ADAPTERS = {key: module.decode for module in (jupiter, meteora, orca, raydium) for key in module.PROGRAMS}


def _inspect(tx: object) -> dict[str, Any]:
    record = as_object(tx)
    calls = instructions(record)
    signature = as_array(as_object(record["transaction"])["signatures"])[0]
    swaps: list[dict[str, Any]] = []
    routes: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for ix in calls:
        decoder = _ADAPTERS.get(ix.program)
        if decoder is None or (ix.inner is not None and ix.data.startswith(bytes.fromhex("e445a52e51cb9a1d"))):
            continue
        ident = {"program": ix.program, "outer": ix.outer, "inner": ix.inner}
        try:
            leg = decoder(ix)
        except ValueError as exc:
            excluded.append({**ident, "reason": str(exc)})
            continue
        # Raw u64 values are always strings at the JSON boundary, including for JS consumers.
        ratio = Fraction(leg.amount_out * 10**leg.input_decimals, leg.amount_in * 10**leg.output_decimals)
        item = {
            **ident,
            **asdict(leg),
            "amount_in": str(leg.amount_in),
            "amount_out": str(leg.amount_out),
            "output_per_input": str(ratio),
        }
        (routes if ix.program in jupiter.PROGRAMS else swaps).append(item)
    reason = "unsupported_program"
    if routes or swaps:
        reason = "not_verified"
    elif excluded:
        reason = next(
            (i["reason"] for i in excluded if i["reason"] != "unsupported_instruction"), "unsupported_instruction"
        )
    return {
        "chain_verified": False,
        "reason": reason,
        "scope": "matched_instructions_only",
        "signature": signature,
        "slot": record["slot"],
        "block_time": record.get("blockTime"),
        "routes": routes,
        "swaps": swaps,
        "excluded": excluded,
    }


def replay(tx: object) -> dict[str, Any]:
    """Saved results can demonstrate arithmetic but cannot assert chain provenance."""
    try:
        return _inspect(tx)
    except ValueError as exc:
        return {"chain_verified": False, "reason": str(exc), "swaps": [], "routes": [], "excluded": []}


def verify(signature: str, *, expected_slot: int | None = None, record_to: Path | None = None) -> dict[str, Any]:
    """Only accept bytes returned by the configured mainnet client, never a supplied result."""
    try:
        tx = fetch_finalized(signature, expected_slot=expected_slot)
    except ValueError as exc:
        failure: dict[str, Any] = {
            "chain_verified": False,
            "reason": str(exc),
            "swaps": [],
            "routes": [],
            "excluded": [],
        }
        if isinstance(exc, FinalityError):
            failure["commitment"] = exc.commitment
        elif isinstance(exc, MissingStatusError):
            failure["missing_status_current"] = exc.current
        return failure
    if record_to is not None:
        with record_to.open("x", encoding="utf-8") as dest:
            json.dump(tx, dest, ensure_ascii=False, indent=2, allow_nan=False)
            dest.write("\n")
    report = replay(tx)
    report["commitment"] = "finalized"
    if report["swaps"] or report["routes"]:
        report.update(chain_verified=True, reason="verified")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_mutually_exclusive_group(required=True)
    choices.add_argument("--file", type=Path)
    choices.add_argument("--signature")
    parser.add_argument("--expected-slot", type=int)
    parser.add_argument("--record", type=Path, help="Save public RPC result to a new file")
    args = parser.parse_args(argv)
    if args.file and (args.record is not None or args.expected_slot is not None):
        parser.error("--record and --expected-slot require --signature")
    try:
        if args.file:
            with args.file.open("rb") as f:
                raw = f.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError
            report = replay(
                json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
            )
        else:
            report = verify(args.signature, expected_slot=args.expected_slot, record_to=args.record)
    except (OSError, ValueError, RecursionError):
        parser.error("invalid input or output file, existing files are never overwritten")
    print(json.dumps(report, indent=2))
    return 0 if report["routes"] or report["swaps"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
