"""Replay a validated, ordered ledger batch. Persist only on explicit --apply."""

import json
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from pydantic import ValidationError

from trades.adapters.solana import as_array, reject_constant, unique_fields
from trades.schemas.ledger import Movement
from trades.services.ledger import BalanceMismatch, post


class Command(BaseCommand):
    help = __doc__ or "Reconcile ledger events"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("file", type=Path)
        parser.add_argument("--account", required=True)
        parser.add_argument("--method", required=True, choices=("FIFO", "LIFO", "AVERAGE"))
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args: Any, **opts: Any) -> str:
        try:
            with opts["file"].open("rb") as src:
                raw = src.read(4194305)
            if len(raw) > 4194304:
                raise ValueError
            rows = as_array(
                json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
            )
            batch = [Movement.model_validate(item) for item in rows]
        except (OSError, ValueError, ValidationError, RecursionError):
            raise CommandError("invalid_ledger_input") from None
        try:
            with transaction.atomic():
                reports = post(opts["account"], opts["method"], batch)
                if not opts["apply"]:
                    transaction.set_rollback(True)
        except BalanceMismatch as exc:
            raise CommandError(json.dumps({"status": "balance_mismatch", "differences": exc.differences})) from None
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        return json.dumps({"applied": opts["apply"], "entries": reports})
