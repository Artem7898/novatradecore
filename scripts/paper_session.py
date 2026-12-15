"""Reproducible local OMS scenario. No external I/O beyond files chosen by the operator."""

import argparse
import json
import os
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import django
from django.conf import settings
from django.core.management import call_command
from pydantic import TypeAdapter

DEFAULT = [
    ["create", "p1", "BUY", "2", "150"],
    ["fault", "submit", "lost_ack"],
    ["submit", "p1"],
    ["submit", "p1"],
    ["fill", "p1", "exec-1", "0.5", "150"],
    ["fill", "p1", "exec-1", "0.5", "150"],
    ["replace", "p1", "p2", "1.5", "149"],
    ["submit", "p2"],
    ["fill", "p2", "exec-2", "1.5", "149"],
    ["create", "p3", "SELL", "1", "151"],
    ["submit", "p3"],
    ["fill", "p3", "exec-3", "1", "151"],
    ["create", "p4", "BUY", "1", "150"],
    ["submit", "p4"],
    ["disconnect"],
    ["reconnect"],
]
ENV = {
    "PYTHON_DOTENV_DISABLED": "1",
    "DJANGO_SETTINGS_MODULE": "config.settings.test",
    "TEST_DATABASE_ENGINE": "sqlite",
}


def bootstrap():
    if settings.configured:
        raise RuntimeError("run_in_new_process")
    with patch.dict(os.environ, ENV, clear=True):
        django.setup()
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3" or db["NAME"] != ":memory:":
            raise RuntimeError("expected_isolated_database")
        call_command("migrate", interactive=False, verbosity=0)


def amount(value):
    import re

    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,18})?", value):
        raise ValueError("decimal_string_required")
    return Decimal(value)


def step(desk, cmd):
    from trades.controls.journal import Request
    from trades.controls.sandbox import EXAMPLE

    match cmd:
        case ["create", client, side, qty, price]:
            fields = EXAMPLE.model_dump()
            fields.update(client_id=client, side=side, price=amount(price), quantity=amount(qty))
            return desk.create(Request.model_validate(fields)).state
        case ["submit", client]:
            return desk.submit(client).state
        case ["cancel", client]:
            return desk.cancel(client).state
        case ["expire", client]:
            return desk.expire(client).state
        case ["fill", client, ref, qty, price]:
            return desk.fill(client, ref, quantity=amount(qty), price=amount(price)).state
        case ["replace", client, new, qty, price]:
            return desk.replace(client, new, quantity=amount(qty), price=amount(price)).state
        case ["fault", action, error]:
            desk.venue.inject_fault(action, error)
            return "armed"
        case ["disconnect"]:
            return [s.request.client_id for s in desk.disconnect()]
        case ["reconnect"]:
            desk.venue.reconnect()
            return "connected"
        case ["halt"] | ["resume"]:
            fn = desk.policy.flags.halt if cmd[0] == "halt" else desk.policy.flags.resume
            return fn(actor="ops", reason="paper scenario")
        case _:
            raise ValueError("unknown_command_or_arity")


def run(commands, work, snapshot=None):
    from trades.controls.journal import digest, read_events, verify
    from trades.controls.reconciliation import BreakQueue, Record
    from trades.controls.retention import Quote, QuoteStore
    from trades.controls.sandbox import START, sandbox
    from trades.controls.statement import statement
    from trades.controls.surveillance import Execution, report
    from trades.controls.venue import VenueError
    from trades.models import PaperOrder

    desk = sandbox(work)
    steps = []
    for n, cmd in enumerate(commands, 1):
        try:
            outcome = step(desk, cmd)
        except VenueError as exc:
            if not exc.uncertain:
                raise
            outcome = {"uncertain": exc.code}
        except (ValueError, PaperOrder.DoesNotExist) as exc:
            raise ValueError(f"step {n}: {exc}") from exc
        steps.append({"step": n, "request": cmd, "result": outcome})
    events = list(read_events(desk.firm))
    if not events:
        raise ValueError("no_order_events")
    orders = verify(desk.firm)
    rows = statement(events, orders, desk.policy.capital["account-1"].buying_power)
    ts = int(START.timestamp())
    quotes = QuoteStore(work / "quotes.sqlite3")
    quotes.append(Quote("SOL/USDC", "reference", ts * 10**9, Decimal("149.90"), Decimal("150.10")))
    executions = [Execution.from_quotes(f, at=ts, quotes=quotes.query(f.symbol)) for f in rows if f.kind == "fill"]
    queue = BreakQueue()
    if snapshot:
        external = TypeAdapter(list[Record]).validate_json(snapshot.read_bytes(), strict=True)
        queue.periodic(rows, external, at=ts)
    return {
        "mode": "paper",
        "book": desk.firm,
        "as_of": START.isoformat(),
        "steps": steps,
        "events": [e.model_dump(mode="json") for e in events],
        "head": digest(events[-1]),
        "statement": [r.model_dump(mode="json", exclude_none=True) for r in rows],
        "comparison": "provided_snapshot" if snapshot else "not_requested",
        "breaks": [b.model_dump(mode="json") for b in queue.pending],
        "surveillance": report(executions),
        "limits": json.loads(desk.policy.limits.dump()),
        "limits_head": desk.policy.limits.head,
    }


def replay(path, expected):
    from trades.controls.journal import decode, fold
    from trades.controls.sandbox import EXAMPLE
    from trades.controls.statement import statement

    raw = json.loads(path.read_bytes())
    if not isinstance(raw, dict) or not isinstance(raw.get("events"), list) or not raw["events"]:
        raise ValueError("invalid_paper_log")
    events = [decode(obj) for obj in raw["events"]]
    orders, head = fold(EXAMPLE.firm, events)
    if head != raw.get("head") or head != expected:
        raise ValueError("untrusted_head")
    rows = statement(events, orders, Decimal(10000))
    if raw.get("statement") != [r.model_dump(mode="json", exclude_none=True) for r in rows]:
        raise ValueError("statement_mismatch")
    return {"verified": "order_events_and_statement", "head": head, "events": len(events), "orders": len(orders)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--scenario", type=Path, help="JSON array of paper commands")
    mode.add_argument("--replay", type=Path, help="rebuild the order states and statement")
    mode.add_argument("--example", action="store_true", help="print the default commands")
    p.add_argument("--head", help="trusted final journal digest, required for --replay")
    p.add_argument("--venue", type=Path, help="independent JSON array of normalized venue records")
    p.add_argument("--output", type=Path, help="write a new JSON report without overwriting")
    args = p.parse_args()
    if args.example:
        print(json.dumps(DEFAULT, indent=2))
        return
    if bool(args.replay) != bool(args.head) or (args.replay and args.venue):
        p.error("use --replay with --head, without --venue")
    bootstrap()
    try:
        with TemporaryDirectory() as work:
            if args.replay:
                result = replay(args.replay, args.head)
            else:
                commands = (
                    DEFAULT
                    if args.scenario is None
                    else TypeAdapter(list[list[str]]).validate_json(args.scenario.read_bytes(), strict=True)
                )
                if not 1 <= len(commands) <= 500:
                    raise ValueError("expected_1_to_500_commands")
                result = run(commands, Path(work), args.venue)
            content = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2)
            if args.output:
                with args.output.open("x", encoding="utf-8") as f:
                    f.write(content + "\n")
                print(result["head"])
            else:
                print(content)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    main()
