"""Read-only USD trial balance and reconciliation under the ledger writer's book lock."""

from collections import defaultdict
from decimal import Context, Decimal, localcontext
from typing import Any, cast

from django.db import transaction
from django.db.models import Prefetch

from trades.domain.postings_v1 import postings
from trades.models import JournalPosting, LedgerBook, LedgerEntry, Position


def _usd(value: Decimal) -> str:
    return format(value, ".18f")


@transaction.atomic
def trial_balance(account: str) -> dict[str, Any]:
    """Compare posted pairs with source movements, inventory and realized results."""
    book = LedgerBook.objects.select_for_update().get(account=account)
    entries = (
        LedgerEntry.objects.filter(book=book)
        .order_by("sequence")
        .prefetch_related(Prefetch("postings", to_attr="journal_lines"))
    )
    debit: defaultdict[str, Decimal] = defaultdict(Decimal)
    credit: defaultdict[str, Decimal] = defaultdict(Decimal)
    quantities: dict[str, Decimal] = {}
    differences: list[str] = []
    movements = lines = 0
    with localcontext(Context(prec=90)):
        for entry in entries.iterator(chunk_size=500):
            movements += 1
            if entry.sequence != movements or entry.event_id != entry.payload["event_id"]:
                differences.append(f"source:{entry.sequence}")
            asset = str(entry.payload["asset"])
            quantities[asset] = Decimal(str(entry.payload["after"]))
            if "destination" in entry.payload:
                quantities[str(entry.payload["destination"])] = Decimal(str(entry.payload["destination_after"]))
            actual = cast(list[JournalPosting], getattr(entry, "journal_lines", []))
            expected = postings(entry.payload, entry.report)
            if [(p.line, p.debit, p.credit, p.amount_usd) for p in actual] != [
                (n, *pair) for n, pair in enumerate(expected, start=1)
            ]:
                differences.append(f"postings:{entry.sequence}")
            for row in actual:
                debit[row.debit] += row.amount_usd
                credit[row.credit] += row.amount_usd
            lines += len(actual)

        def balance(code: str) -> Decimal:
            return debit.get(code, Decimal(0)) - credit.get(code, Decimal(0))

        positions = {p.asset: p for p in Position.objects.filter(book=book)}
        for asset in sorted(quantities.keys() | positions.keys()):
            pos = positions.get(asset)
            if pos is None or asset not in quantities:
                differences.append(f"position:{asset}")
                continue
            fees = balance(f"expense:fees:{asset}")
            funding = -balance(f"income:funding:{asset}") - balance(f"expense:funding:{asset}")
            profit = -balance(f"income:sale:{asset}") - balance(f"expense:sale:{asset}") + funding - fees
            for field, value in (
                ("quantity", quantities[asset]),
                ("cost", balance(f"inventory:{asset}")),
                ("fees", fees),
                ("funding", funding),
                ("realized", profit),
            ):
                if getattr(pos, field) != value:
                    differences.append(f"{field}:{asset}")

        total_debit = sum(debit.values(), Decimal(0))
        total_credit = sum(credit.values(), Decimal(0))
        accounts = {
            name: {
                "debit_usd": _usd(debit[name]),
                "credit_usd": _usd(credit[name]),
                "balance_usd": _usd(balance(name)),
            }
            for name in sorted(debit.keys() | credit.keys())
        }
        return {
            "account": account,
            "movements": movements,
            "postings": lines,
            "accounts": accounts,
            "debit_usd": _usd(total_debit),
            "credit_usd": _usd(total_credit),
            "balanced": total_debit == total_credit,
            "reconciled": not differences and total_debit == total_credit,
            "differences": differences,
        }
