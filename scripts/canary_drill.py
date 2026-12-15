"""Low-rate blue/green rehearsal using two local checkouts and a new test database."""

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from psycopg import sql

HOST = "127.0.0.1"
BLUE = 9321
GREEN = 9322

# Test settings use local-memory caching. Share only a dedicated test Redis
# prefix and a random client token between the two isolated ASGI processes.
_SERVER = """
import os, sys
import uvicorn
from django.conf import settings

settings.INGEST_API_TOKENS = {"canary": os.environ.pop("CANARY_TOKEN")}
settings.CACHES = {"default": {
    "BACKEND": "django.core.cache.backends.redis.RedisCache",
    "LOCATION": os.environ["TEST_REDIS_URL"],
    "KEY_PREFIX": os.environ["DATABASE_NAME"],
    "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
}}
uvicorn.run("config.asgi:application", fd=int(sys.argv[1]), access_log=False)
"""


def require(condition: bool, note: str) -> None:
    if not condition:
        raise RuntimeError(note)


def create_database() -> None:
    env = os.environ
    require(env.get("DJANGO_SETTINGS_MODULE") == "config.settings.test", "Test settings required")
    require(env.get("TEST_DATABASE_ENGINE") == "postgresql", "PostgreSQL test settings required")
    require(env.get("DATABASE_HOST") == HOST, "Use loopback PostgreSQL")
    require(urlsplit(env["TEST_REDIS_URL"]).hostname == HOST, "Use loopback test Redis")
    name = env["DATABASE_NAME"]
    require(bool(re.fullmatch(r"ntc_canary_[a-f0-9]{12}", name)), "Expected a new ntc_canary_<12 hex> database")
    with connect("postgres") as db:
        # CREATE DATABASE fails on an existing name. Never reuse or drop an existing database.
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def connect(name: str) -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(
        dbname=name,
        host=HOST,
        port=os.environ["DATABASE_PORT"],
        user=os.environ["DATABASE_USER"],
        password=os.environ["DATABASE_PASSWORD"],
        connect_timeout=3,
        autocommit=True,
    )


@contextmanager
def worker(repo: Path, port: int, token: str) -> Generator[None, None, None]:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        fd = sock.fileno()
        proc = subprocess.Popen(
            [sys.executable, "-E", "-B", "-c", _SERVER, str(fd)],
            pass_fds=(fd,),
            cwd=repo,
            env={**os.environ, "CANARY_TOKEN": token},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                require(proc.poll() is None and time.monotonic() < deadline, f"Worker {port} failed startup")
                time.sleep(0.05)
            yield
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


class Drill:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(32)
        self.ids: dict[str, str] = {}
        self.posts: Counter[int] = Counter()
        self.probes: list[float] = []

    def request(self, port: int, key: str = "", expected: int = 200) -> None:
        # One shared serial client. At least 270 ms between responses and the next request.
        time.sleep(0.27)
        http = HTTPConnection(HOST, port, timeout=3)
        started = time.monotonic()
        try:
            if key:
                body = {
                    "symbol": "SOL/USDT",
                    "side": "BUY",
                    "quantity": "10.500000000",
                    "price": "150.250000001" if expected == 409 else "150.250000000",
                    "exchange_id": "canary",
                    "trade_id": key,
                }
                http.request(
                    "POST",
                    "/api/v1/trades/ingest/",
                    json.dumps(body),
                    {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
                )
            else:
                http.request("GET", "/health/ready/")
            response = http.getresponse()
            require(
                response.status == expected,
                f"Port {port}, {key or 'readiness'} expected {expected}, got {response.status}",
            )
            result = json.loads(response.read())
        finally:
            http.close()
        if not key:
            require(result["status"] == "ok", "Readiness failed")
            self.probes.append(1000 * (time.monotonic() - started))
        elif expected == 201:
            require(key not in self.ids, "Unexpected creation")
            self.ids[key] = result["id"]
        elif expected == 200:
            require(result["id"] == self.ids[key], "Event identity changed on replay")
        if key:
            self.posts[expected] += 1

    def migrate(self, repo: Path, *, probe: bool = False) -> None:
        start = time.monotonic()
        probes = len(self.probes)
        overlapped = 0
        with subprocess.Popen(
            [sys.executable, "-E", "-B", "manage.py", "migrate", "--noinput"],
            cwd=repo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proc:
            if probe:
                while proc.poll() is None:
                    require(time.monotonic() - start < 60, "Migration timeout")
                    self.request(BLUE)
                    overlapped += int(proc.poll() is None)
            require(proc.wait(timeout=60) == 0, "Forward migration failed")
        duration = time.monotonic() - start
        with connect(os.environ["DATABASE_NAME"]) as db:
            applied = db.execute("SELECT name FROM django_migrations WHERE app='trades' ORDER BY name").fetchall()
            stage = "0006_risk_decision" if probe else "0004_concurrent_symbol_index"
            require(bool(applied) and applied[-1] == (stage,), "Unexpected migration state")
        print(
            f"{stage} and checks: {duration:.2f}s, {len(self.probes) - probes} probes, {overlapped} before process exit"
        )

    def validate(self, green_writes: int) -> None:
        with connect(os.environ["DATABASE_NAME"]) as db:
            stages = db.execute("SELECT name FROM django_migrations WHERE app='trades' ORDER BY name").fetchall()
            require(len(stages) == 6 and stages[-1] == ("0006_risk_decision",), "Unexpected migration state")
            rows = db.execute(
                "SELECT t.trade_id, t.id::text, r.trade_id IS NOT NULL, t.price=150.25 AND t.quantity=10.5 "
                "AND t.notional=1577.625 FROM trades_trade t "
                "LEFT JOIN trades_riskdecision r ON r.trade_id=t.id "
                "WHERE t.exchange_id='canary'"
            ).fetchall()
            stored = {key: pk for key, pk, _, valid in rows if valid}
            require(len(rows) == len(self.ids) and stored == self.ids, "Incorrect trade rows")
            expected = {f"green-{n}" for n in range(1, green_writes + 1)}
            require({key for key, _, audited, _ in rows if audited} == expected, "Audit mismatch")
            print(f"Verified schema 0006, {len(rows)} trades and {green_writes} green risk decisions")

    def run(self, blue: Path, green: Path) -> None:
        self.migrate(blue)
        with worker(blue, BLUE, self.token):
            self.request(BLUE)
            for status in (201, 200, 409):
                self.request(BLUE, "blue-1", status)
            self.migrate(green, probe=True)
            self.request(BLUE)
            with worker(green, GREEN, self.token):
                self.request(GREEN)
                # Deterministic 90/10, 50/50 and 0/100 POST routing.
                self.request(BLUE, "blue-2", 201)
                for _ in range(8):
                    self.request(BLUE, "blue-1")
                self.request(GREEN, "green-1", 201)
                self.request(BLUE)
                self.request(GREEN)
                self.request(BLUE, "green-1")
                self.request(GREEN, "blue-2")
                self.request(GREEN)
                for status in (201, 200, 409):
                    self.request(GREEN, "green-2", status)
                self.request(BLUE)
                self.validate(2)
            # Application rollback. Keep the expanded schema and the old process running.
            self.request(BLUE)
            self.request(BLUE, "green-2")
            self.request(BLUE, "green-2", 409)
            self.request(BLUE, "blue-3", 201)
            self.request(BLUE, "blue-3")
            self.request(BLUE)
            self.validate(2)
            with worker(green, GREEN, self.token):
                self.request(GREEN)
                self.request(GREEN, "blue-3")
                for status in (201, 200, 409):
                    self.request(GREEN, "green-3", status)
                self.request(GREEN)
                self.validate(3)
        print(
            f"POST statuses {dict(self.posts)}, ready {len(self.probes)}/{len(self.probes)}, max {max(self.probes):.1f} ms"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("blue", type=Path)
    parser.add_argument("green", type=Path)
    args = parser.parse_args()
    for repo, version in ((args.blue, 4), (args.green, 6)):
        migrations = sorted((repo / "trades/migrations").glob("[0-9]*.py"))
        require(len(migrations) == version and not (repo / ".env").exists(), "Use clean, pinned source archives")
    create_database()
    Drill().run(args.blue, args.green)


if __name__ == "__main__":
    main()
