"""Probe a private copy of the dashboard without touching the test runner's database."""

import json
import os
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path

from scripts.trade_walkthrough import TRADES

# Let the OS allocate the port inside the serving process. Keep SQLite in the
# same thread for migrations, seeding and all HTTP requests.
_CHILD = """
from wsgiref.simple_server import make_server
from scripts.dashboard_walkthrough import build_app

app = build_app()
from django.conf import settings
from django.db import connection
from trades.models import OutboxEvent, RiskDecision, Trade

assert settings.NOVA_DEMO_DASHBOARD and not settings.NOVA_DEMO_RPC
assert not settings.NOVA_OUTBOX_ENABLED and not settings.NOVA_PG_INSERT
assert not settings.INGEST_API_TOKENS and not settings.NOVA_METRICS_TOKEN
assert connection.vendor == 'sqlite' and connection.settings_dict['NAME'] == ':memory:'
with connection.cursor() as cursor:
    cursor.execute('PRAGMA query_only')
    assert cursor.fetchone() == (1,)
assert Trade.objects.count() == RiskDecision.objects.count() == 3
assert not OutboxEvent.objects.exists()
with make_server('127.0.0.1', 0, app) as server:
    print(server.server_port, flush=True)
    server.serve_forever()
"""


def test_read_only_dashboard_walkthrough() -> None:
    env = {
        **os.environ,
        "NOVA_DEMO_DASHBOARD": "false",
        "NOVA_DEMO_RPC": "true",
        "NOVA_OUTBOX_ENABLED": "true",
        "NOVA_PG_INSERT": "true",
        "NOVA_METRICS_TOKEN": "ignore-me",
        "TEST_DATABASE_ENGINE": "invalid-if-inherited",
    }
    with subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        env=env,
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            port = int(proc.stdout.readline())

            def fetch(path: str, expected: int = 200, method: str = "GET") -> bytes:
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path)
                    response = conn.getresponse()
                    assert response.status == expected, (method, path)
                    return response.read()
                finally:
                    conn.close()

            fetch("/", 302)
            assert "Обзор сделок" in fetch("/dashboard/").decode()
            for path in ("/health/live/", "/health/ready/"):
                assert json.loads(fetch(path))["status"] == "ok"
            assert json.loads(fetch("/dashboard/solana/"))["examples"]
            for path in ("/admin/", "/metrics/", "/api/v2/trades/", "/api/v1/trades/ingest/", "/other/"):
                fetch(path, 404)
                fetch(path, 404, "POST")
            fetch("/dashboard/solana/", 403, "POST")
            fetch("/dashboard/data/", 405, "POST")
            fetch("/dashboard/", 405, "PUT")
            stats = json.loads(fetch("/dashboard/data/?minutes=60"))
            assert stats["total"] == len(TRADES) == 3
            assert (stats["buys"], stats["sells"], stats["high_risk"]) == (2, 1, 1)
            assert stats["turnover"] == [{"currency": "USDC", "amount": "1202122.5"}]
            assert stats["symbols"] == [{"symbol": "SOL/USDC", "total": 3, "high_risk": 1}]
            assert stats["metrics"]["requests"] >= 5
            assert stats["metrics"]["ingest_requests"] == stats["metrics"]["rpc_count"] == 0
        finally:
            proc.terminate()
            proc.wait(timeout=10)
