"""Frozen rules used both by migration 0012 and by journal writers for book version 1."""

from collections.abc import Mapping
from decimal import Context, Decimal, localcontext
from typing import NamedTuple


class Posting(NamedTuple):
    debit: str
    credit: str
    amount_usd: Decimal


def postings(payload: Mapping[str, object], report: Mapping[str, object]) -> list[Posting]:
    """Use the ledger's rounded USD amounts, never today's FX or the caller's decimal context."""
    lines: list[Posting] = []

    def pair(debit: str, credit: str, value: Decimal) -> None:
        if value:
            lines.append(Posting(debit, credit, value))

    with localcontext(Context(prec=90)):
        if report["version"] != 1 or payload["asset"] != report["asset"] or payload["event_id"] != report["event_id"]:
            raise ValueError("inconsistent_ledger_entry")
        asset = payload["asset"]
        inventory = f"inventory:{asset}"
        settlement = f"settlement:{payload['quote']}"
        gross = Decimal(str(report["gross_usd"]))
        basis = Decimal(str(report["released_basis_usd"]))
        fees = Decimal(str(report["fees_usd"]))
        funding = Decimal(str(report["funding_usd"]))
        realized = funding - fees
        match payload["kind"]:
            case "BUY":
                pair(inventory, settlement, gross)
            case "SELL":
                pair(settlement, inventory, min(basis, gross))
                if gross > basis:
                    pair(settlement, f"income:sale:{asset}", gross - basis)
                elif gross < basis:
                    pair(f"expense:sale:{asset}", inventory, basis - gross)
                realized += gross - basis
            case "DEPOSIT":
                pair(inventory, f"capital:{asset}", Decimal(str(payload["basis_usd"])))
            case "WITHDRAW":
                pair(f"capital:{asset}", inventory, basis)
            case "WRAP" | "UNWRAP":
                pair(f"inventory:{payload['destination']}", inventory, basis)
            case "FUNDING":
                if funding > 0:
                    pair(settlement, f"income:funding:{asset}", funding)
                else:
                    pair(f"expense:funding:{asset}", settlement, -funding)
            case "FEE":
                pass
            case _:
                raise ValueError("unknown_movement")
        pair(f"expense:fees:{asset}", settlement, fees)
        if realized != Decimal(str(report["realized_delta_usd"])):
            raise ValueError("journal_profit_mismatch")
    return lines
