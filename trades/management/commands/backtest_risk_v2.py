"""Replay historical fills against a registered shadow policy without database access."""

import json
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from trades.adapters.solana import as_array, reject_constant, unique_fields
from trades.services.risk_v2 import Limits, Observation, Review, Revision, backtest, check_history


def _read(path: Path) -> object:
    with path.open("rb") as stream:
        raw = stream.read(4_194_305)
    if len(raw) > 4_194_304:
        raise ValueError("oversize")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)


class Command(BaseCommand):
    help = __doc__ or "Shadow risk replay"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("events", type=Path)
        parser.add_argument("--policy", type=Path, required=True)
        parser.add_argument("--history", type=Path, required=True)
        parser.add_argument("--reviews", type=Path)
        parser.add_argument("--kill-switch", action="store_true")

    def handle(self, *args: Any, **options: Any) -> str:
        try:
            limits = Limits.model_validate(_read(options["policy"]))
            revisions = [Revision.model_validate(item) for item in as_array(_read(options["history"]))]
            events = [Observation.model_validate(item) for item in as_array(_read(options["events"]))]
            rows = as_array(_read(options["reviews"]), allow_empty=True) if options.get("reviews") else []
            reviews = [Review.model_validate(item) for item in rows]
        except (OSError, ValueError, RecursionError):
            raise CommandError("invalid_risk_input") from None
        try:
            check_history(limits, revisions)
            report = backtest(limits, events, reviews, kill_switch=options["kill_switch"])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        return json.dumps(report, sort_keys=True)
