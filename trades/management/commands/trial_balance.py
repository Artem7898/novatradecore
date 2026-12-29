"""Print a USD trial balance and stop on any inconsistency."""

import json
from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from trades.models import LedgerBook
from trades.services.double_entry import trial_balance


class Command(BaseCommand):
    help = __doc__ or "Check a ledger's trial balance"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--account", required=True)

    def handle(self, *args: Any, **opts: Any) -> str:
        try:
            result = trial_balance(opts["account"])
        except LedgerBook.DoesNotExist:
            raise CommandError("unknown_book") from None
        except (KeyError, ValueError, ArithmeticError):
            raise CommandError("invalid_ledger_entry") from None
        report = json.dumps(result, sort_keys=True)
        if not result["reconciled"]:
            raise CommandError(report)
        return report
