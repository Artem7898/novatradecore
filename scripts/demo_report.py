"""Regenerate the demo's built-in accounting and shadow risk comparisons on a lab database."""

import json
from io import StringIO
from pathlib import Path
from uuid import uuid4

import django
from django.core.management import call_command

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "trades" / "templates" / "trades" / "replays.html"


def render() -> str:
    books, policies = {}, {}
    fixtures = ROOT / "tests" / "fixtures"
    for method in ("FIFO", "LIFO", "AVERAGE"):
        result = json.loads(
            call_command(
                "reconcile_book",
                str(fixtures / "ledger/book.json"),
                account=f"demo-{uuid4().hex}",
                method=method,
                stdout=StringIO(),
            )
        )
        if result["applied"]:
            raise RuntimeError("Preview must never persist entries")
        books[method] = [
            {
                k: item[k]
                for k in (
                    "event_id",
                    "realized_usd",
                    "closing_quantity",
                    "position_cost_usd",
                    "fees_usd",
                    "released_basis_usd",
                )
            }
            for item in result["entries"]
        ]
    for mode in ("basic", "review", "kill"):
        result = json.loads(
            call_command(
                "backtest_risk_v2",
                str(fixtures / "risk_v2/events.json"),
                policy=ROOT / "infra/risk/limits-v2.0.0.json",
                history=ROOT / "infra/risk/revisions.json",
                reviews=fixtures / "risk_v2/reviews.json" if mode == "review" else None,
                kill_switch=mode == "kill",
                stdout=StringIO(),
            )
        )
        policies[mode] = [
            dict(id=row["trade_id"], verdict=row["verdict"], pre=row["pre"]["reasons"], post=row["post"]["reasons"])
            for row in result["decisions"]
        ]
    payload = (
        json.dumps({"ledger": books, "policies": policies}, sort_keys=True)
        .replace("<", "\\u003c")
        .replace("{%", "\\u007b%")
        .replace("{{", "\\u007b{")
    )
    return f'<script id="demo-report" type="application/json">{payload}</script>\n'


if __name__ == "__main__":
    django.setup()
    DESTINATION.write_text(render(), encoding="utf-8")
