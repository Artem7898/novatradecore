"""Reconstruct v1 versus shadow-v2 counts from committed records, including previous processes."""

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from trades.models import FillRecord


class Command(BaseCommand):
    help = __doc__ or "Compare risk decisions by recorded policy"

    def handle(self, *args: Any, **options: Any) -> str:
        rows = FillRecord.objects.values_list(
            "trade__risk_decision__rules_version",
            "decision__version",
            "decision__policy_sha256",
            "trade__risk_decision__is_high_risk",
            "decision__post__action",
            "decision__pre__action",
        ).annotate(total=Count("pk"))
        profiles: dict[tuple[str, str, str], dict[str, int]] = {}
        for v1, v2, digest, high, post, pre, n in rows:
            if not (
                v1
                and v2
                and digest
                and type(high) is bool
                and post in ("breach", "ok")
                and pre in ("review", "allow", "block")
            ):
                raise CommandError("Incomplete risk comparison evidence")
            counts = profiles.setdefault((v1, v2, digest), dict(comparisons=0, v1_only=0, v2_only=0, both=0, reviews=0))
            counts["comparisons"] += n
            counts["v1_only"] += n * int(high and post == "ok")
            counts["v2_only"] += n * int(not high and post == "breach")
            counts["both"] += n * int(high and post == "breach")
            counts["reviews"] += n * int(pre == "review")
        return json.dumps(
            [
                dict(v1=v1, v2=v2, policy_sha256=digest, **counts)
                for (v1, v2, digest), counts in sorted(profiles.items())
            ]
        )
