"""Relay committed outbox records and materialize notifications from Redis Streams."""

import json
import time
from argparse import ArgumentParser
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections
from redis.exceptions import RedisError

from trades.models import OutboxEvent
from trades.services.events import broker, pump, replay, stream_key


class Command(BaseCommand):
    help = __doc__ or "Deliver committed notifications"

    def add_arguments(self, parser: ArgumentParser) -> None:
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--once", action="store_true")
        mode.add_argument("--dead", action="store_true")
        mode.add_argument("--replay", type=UUID)
        parser.add_argument("--limit", type=int, default=50)

    def handle(self, *args: Any, **opts: Any) -> str:
        limit = opts["limit"]
        if not settings.NOVA_OUTBOX_ENABLED or not 1 <= limit <= 500:
            raise CommandError("Enable NOVA_OUTBOX_ENABLED and set --limit between 1 and 500")
        if opts["dead"]:
            rows = (
                OutboxEvent.objects.filter(state="dead")
                .order_by("created_at")
                .values("event_id", "kind", "attempts", "last_error")
            )
            return json.dumps(list(rows[:limit]), default=str)
        if opts["replay"]:
            if not replay(opts["replay"]):
                raise CommandError("No matching dead letter")
            return json.dumps({"requeued": str(opts["replay"])})
        try:
            stream_key()
            stream = broker()
        except (ValueError, RedisError, OSError):
            raise CommandError("Invalid event broker configuration") from None
        try:
            while True:
                close_old_connections()
                try:
                    result = pump(stream, limit)
                except (DatabaseError, RedisError, OSError):
                    if opts["once"]:
                        raise CommandError("Event store or broker unavailable") from None
                    self.stderr.write("event_worker_unavailable")
                    time.sleep(2)
                    continue
                if opts["once"]:
                    return json.dumps(result)
                if not result["processed"] and not result["acknowledged"]:
                    time.sleep(1)
        finally:
            stream.close()
            close_old_connections()
