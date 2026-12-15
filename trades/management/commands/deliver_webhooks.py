"""Preview or send one bounded batch of risk and conflict notifications."""

import json
from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from trades.services.webhooks import deliver


class Command(BaseCommand):
    help = __doc__ or "Deliver webhook notifications"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--send", action="store_true", help="Send by HTTPS when explicitly enabled")
        parser.add_argument("--limit", type=int, default=25, help="Batch size from 1 to 100")
        parser.add_argument("--retry-failed", action="store_true", help="Only restart terminal failures")

    def handle(self, *args: Any, **options: Any) -> str:
        try:
            result = deliver(send=options["send"], limit=options["limit"], retry_failed=options["retry_failed"])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        return json.dumps(result, sort_keys=True)
