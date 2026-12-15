"""Exercise the standalone demo, including isolation from inherited settings."""

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_walkthrough_json_runs_offline() -> None:
    isolated = """
import runpy, sys
def guard(event, args):
    if event in {"socket.connect", "socket.sendto", "socket.getaddrinfo"}:
        raise AssertionError(event)
    if event == "sqlite3.connect" and args[0] != ":memory:":
        raise AssertionError("disk database")
    if event == "open" and str(args[0]).endswith(".env"):
        raise AssertionError("external configuration")
sys.addaudithook(guard)
runpy.run_module("scripts.trade_walkthrough", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", isolated, "--json"],
        env={
            **os.environ,
            "TEST_DATABASE_ENGINE": "postgresql",
            "DJANGO_SETTINGS_MODULE": "ignored",
            "NOVA_OUTBOX_ENABLED": "true",
            "NOVA_ACCESS_POLICY": "invalid",
            "INGEST_API_TOKENS": "ignored",
        },
        cwd=ROOT,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert not result.stderr and b"Bearer" not in result.stdout and b"ignored" not in result.stdout
    report = json.loads(result.stdout)
    assert report["mode"] == "sqlite-memory" and report["count"] == 3
    steps = report["steps"]
    assert [s["id"] for s in steps] == ["buy", "sell", "replay", "conflict", "invalid", "risk", "history"]
    assert [s["status"] for s in steps] == [201, 201, 200, 409, 422, 201, 200]
    buy, sell, replay, conflict, invalid, risk, history = (s["response"] for s in steps)
    assert buy["side"] == "BUY" and sell["side"] == "SELL"
    assert Decimal(buy["notional"]) == Decimal("1502.50") and Decimal(sell["notional"]) == 620
    assert buy["id"] == replay["id"] and conflict["error"] and invalid["error"]
    assert Decimal(risk["notional"]) == 1200000 and risk["risk"]["is_high_risk"]
    assert Decimal(risk["risk"]["risk_score"]) == 60
    rows = {r["trade_id"]: r for r in history["items"]}
    assert set(rows) == {"demo-001", "demo-002", "demo-004"} and history["next_cursor"] is None
    assert Decimal(rows["demo-001"]["price"]) == Decimal("150.25")


def test_walkthrough_terminal() -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.trade_walkthrough"],
        cwd=ROOT,
        capture_output=True,
        check=True,
        timeout=30,
        encoding="utf-8",
    )
    assert not result.stderr and "Bearer" not in result.stdout
    assert "1 200 000,00 USDC" in result.stdout and "HTTP 409" in result.stdout
    assert "HTTP 422" in result.stdout and "В истории три сделки" in result.stdout
