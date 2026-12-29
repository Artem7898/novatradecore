"""Run bounded HTTP scenarios on private, newly created loopback resources.

Use an unused --output path. A completed measurement can have passed=false.
--extended adds the 60-second repeat at 300/s and a 30-second run at 310/s.
--soak-minutes N adds N one-minute windows at 100/s before recovery.
--companion runs a second isolated stack on 9400–9402 at up to 100/s.
--burst-size N groups arrivals in peak stages without changing their count.
No existing database, Redis, web server, secrets file or Docker context is used.
"""

import argparse
import json
import math
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from types import FrameType
from typing import Any, TextIO
from uuid import UUID

import psycopg

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = sorted(path.stem for path in (ROOT / "trades/migrations").glob("[0-9][0-9][0-9][0-9]_*.py"))
HOST = "127.0.0.1"
COMPANION_PORTS = (9400, 9401, 9402)
DOCKER = ("docker", "--host=unix:///var/run/docker.sock")
SERVER = """import socket, sys, uvicorn
sock = socket.socket(fileno=int(sys.argv[1]))
config = uvicorn.Config("config.asgi:application", access_log=False, limit_concurrency=int(sys.argv[2]))
uvicorn.Server(config).run(sockets=[sock])
"""
Report = dict[str, Any]


class LabError(RuntimeError):
    """Fixed diagnostic with no provider message, query, URL or credentials."""


def require(ok: object, note: str) -> None:
    if not ok:
        raise LabError(note)


@dataclass(frozen=True)
class Plan:
    ports: tuple[int, ...] = (9406, 9407, 9408)
    workers: int = 4
    redis_counter: bool = True
    extended: bool = False
    pool_max: int = 8
    concurrency: int = 64
    soak_minutes: int = 0
    companion: bool = False
    burst_size: int = 1

    def __post_init__(self) -> None:
        require(self.ports and len(set(self.ports)) == len(self.ports), "Supply unique lab ports")
        require(all(type(p) is int and 9400 <= p <= 9410 for p in self.ports), "Lab ports must be 9400–9410")
        require(0 <= self.workers <= 16, "Ingestion workers must be 0–16")
        require(1 <= self.pool_max <= 64, "Pool size must be 1–64")
        # Uvicorn counts the readiness connection itself against the concurrency limit.
        require(2 <= self.concurrency <= 256, "Concurrency must be 2–256")
        require(type(self.soak_minutes) is int and 0 <= self.soak_minutes <= 60, "Soak duration must be 0–60 minutes")
        require(not self.companion or set(self.ports).isdisjoint(COMPANION_PORTS), "Companion uses 9400–9402")
        require(type(self.burst_size) is int and 1 <= self.burst_size <= 256, "Burst size must be 1–256")

    def stages(self) -> list[tuple[str, int, int]]:
        phases = [("warmup", 30, 2), ("normal", 100, 12), ("peak", 300, 30)]
        if self.extended:
            phases.extend([("repeat", 300, 60), ("headroom", 310, 30)])
        # Keep the workers, connection pools, Redis and database alive between windows.
        phases.extend((f"soak_{minute:02d}", 100, 60) for minute in range(1, self.soak_minutes + 1))
        return [*phases, ("recovery", 30, 5)]


def parse(argv: list[str] | None) -> tuple[Path, Plan]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--baseline", action="store_true", help="Use zero ingestion workers and the original Redis counter"
    )
    parser.add_argument("--extended", action="store_true")
    parser.add_argument("--companion", action="store_true")
    parser.add_argument("--burst-size", type=int, default=1)
    parser.add_argument("--soak-minutes", type=int, default=0, help="0–60 one-minute windows at 100 requests/s")
    parser.add_argument("--workers", type=int, help="NOVA_INGEST_WORKERS (default 4)")
    parser.add_argument(
        "--redis-counter", action=argparse.BooleanOptionalAction, help="NOVA_REDIS_COUNTER (default true)"
    )
    parser.add_argument("--ports", nargs="+", type=int, default=Plan.ports)
    parser.add_argument("--pool-max", type=int, default=8)
    parser.add_argument("--concurrency", type=int, default=64)
    args = parser.parse_args(argv)
    workers, counter = args.workers, args.redis_counter
    if args.baseline:
        workers, counter = 0, False
    if workers is None:
        raw = os.getenv("NOVA_INGEST_WORKERS", "4")
        require(re.fullmatch(r"[0-9]{1,2}", raw), "Invalid NOVA_INGEST_WORKERS")
        workers = int(raw)
    if counter is None:
        raw = os.getenv("NOVA_REDIS_COUNTER", "true").strip().lower()
        require(raw in ("true", "false"), "Invalid NOVA_REDIS_COUNTER")
        counter = raw == "true"
    return args.output, Plan(
        ports=tuple(args.ports),
        workers=workers,
        redis_counter=counter,
        extended=args.extended,
        pool_max=args.pool_max,
        concurrency=args.concurrency,
        soak_minutes=args.soak_minutes,
        companion=args.companion,
        burst_size=args.burst_size,
    )


def call(args: list[str], *, stdin: str | None = None, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        args, input=stdin, capture_output=True, text=True, cwd=ROOT, env=env, timeout=100, check=False
    )
    if proc.returncode:
        scope = "Docker" if args[0] == "docker" else "Node.js" if args[0] == "node" else "Django"
        raise LabError(f"{scope} subprocess failed")
    return proc.stdout.strip()


def docker(*args: str, stdin: str | None = None) -> str:
    return call([*DOCKER, *args], stdin=stdin, env={"PATH": os.environ["PATH"]})


def stop_container(cid: str, name: str) -> None:
    owner = docker("inspect", "--format", '{{index .Config.Labels "novatrade.capacity"}}', cid)
    require(owner == name, "Refusing to stop an unrelated container")
    docker("stop", cid)


def start_container(stack: ExitStack, name: str, service: str, port: int, command: str) -> tuple[str, str]:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    pinned = re.search(rf"image: ({service}:\S+@sha256:[a-f0-9]{{64}})\s", compose)
    if pinned is None:
        raise LabError("Missing pinned image")
    cid = docker(
        "run",
        "--detach",
        "--rm",
        "--pull=never",
        "--name",
        f"{name}_{service}",
        "--label",
        f"novatrade.capacity={name}",
        "--publish",
        f"{HOST}::{port}",
        "--tmpfs",
        "/run/nt:rw,nosuid,noexec,size=1m",
        "--entrypoint",
        "sh",
        pinned[1],
        "-ec",
        command,
    )
    require(re.fullmatch("[a-f0-9]{64}", cid), "Invalid Docker ID")
    stack.callback(stop_container, cid, name)
    binding = docker("port", cid, f"{port}/tcp")
    require(re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", binding), "Expected loopback-only port")
    return cid, binding.split(":")[1]


def wait_for(check: Callable[[], bool], note: str) -> None:
    end = time.monotonic() + 30
    while not check():
        require(time.monotonic() < end, note)
        time.sleep(0.15)


def environments(plan: Plan, name: str, port: str, cache: str) -> tuple[dict[str, str], dict[str, str]]:
    # Pass only explicitly selected values. Do not merge the caller's .env or database settings.
    app = dict(
        PATH=os.environ["PATH"],
        PYTHONDONTWRITEBYTECODE="1",
        PYTHON_DOTENV_DISABLED="1",
        DJANGO_SETTINGS_MODULE="config.settings.production",
        DATABASE_HOST=HOST,
        DATABASE_PORT=port,
        DATABASE_NAME=name,
        REDIS_URL=cache,
        SECRET_KEY=secrets.token_hex(40),
        ALLOWED_HOSTS=HOST,
        SECURE_SSL_REDIRECT="false",
        INGEST_API_TOKENS=json.dumps({"local-ingestor": secrets.token_hex(32)}),
        INGEST_RATE_LIMIT="200000",
        NOVA_OUTBOX_ENABLED="false",
        NOVA_ACCESS_AUDIT="false",
        NOVA_PG_INSERT="true",
        NOVA_INGEST_WORKERS=str(plan.workers),
        NOVA_REDIS_COUNTER=str(plan.redis_counter).lower(),
        DATABASE_POOL_ENABLED="true",
        DATABASE_POOL_MAX=str(plan.pool_max),
        DATABASE_POOL_WAITING="16",
        DATABASE_POOL_TIMEOUT="2",
        DATABASE_USER=name + "_app",
        DATABASE_PASSWORD=secrets.token_hex(32),
    )
    release = dict(
        app, DATABASE_POOL_ENABLED="false", DATABASE_USER=name + "_release", DATABASE_PASSWORD=secrets.token_hex(32)
    )
    return app, release


def connect(env: Mapping[str, str]) -> psycopg.Connection[tuple[Any, ...]]:
    return psycopg.connect(
        host=HOST,
        hostaddr=HOST,
        port=env["DATABASE_PORT"],
        dbname=env["DATABASE_NAME"],
        user=env["DATABASE_USER"],
        password=env["DATABASE_PASSWORD"],
        connect_timeout=5,
        sslmode="disable",
    )


def provision(stack: ExitStack, plan: Plan) -> tuple[dict[str, str], dict[str, str]]:
    name = "nt_capacity_" + secrets.token_hex(8)
    pg, dbport = start_container(
        stack,
        name,
        "postgres",
        5432,
        'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom | base64)"; exec docker-entrypoint.sh postgres',
    )
    red, rcport = start_container(
        stack,
        name,
        "redis",
        6379,
        "while [ ! -f /run/nt/ok ]; do sleep 0.1; done; exec docker-entrypoint.sh redis-server /run/nt/redis.conf",
    )
    password = secrets.token_hex(32)
    docker(
        "exec",
        "-i",
        red,
        "sh",
        "-ec",
        "umask 077; cat > /run/nt/redis.conf; chown redis:redis /run/nt/redis.conf; touch /run/nt/ok",
        stdin=f"requirepass {password}\n",
    )
    app, release = environments(plan, name, dbport, f"redis://:{password}@{HOST}:{rcport}/0")
    wait_for(
        lambda: (
            docker("exec", pg, "sh", "-c", "pg_isready -h 127.0.0.1 -U postgres -q && echo ready || echo waiting")
            == "ready"
        ),
        "PostgreSQL startup timeout",
    )
    psql = ("exec", "-i", pg, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d")
    docker(*psql, "postgres", stdin=f"CREATE DATABASE {name} TEMPLATE template0;\n")
    fields = {
        "POSTGRES_DB": name,
        "DATABASE_USER": app["DATABASE_USER"],
        "DATABASE_PASSWORD": app["DATABASE_PASSWORD"],
        "MIGRATION_DATABASE_USER": release["DATABASE_USER"],
        "MIGRATION_DATABASE_PASSWORD": release["DATABASE_PASSWORD"],
    }
    settings = "".join(f"\\setenv {k} {v}\n" for k, v in fields.items())
    docker(*psql, name, stdin=settings + (ROOT / "scripts/init_database.sql").read_text(encoding="utf-8"))
    call([sys.executable, "manage.py", "migrate", "--noinput"], env=release)
    with connect(app) as conn:
        migration = conn.execute(
            """SELECT current_database(), array_agg(name ORDER BY name COLLATE "C")
               FROM django_migrations WHERE app='trades'"""
        ).fetchone()
        require(MIGRATIONS and migration == (name, MIGRATIONS), "Unexpected database or schema")
        require(conn.execute("SELECT count(*) FROM trades_trade").fetchone() == (0,), "Expected an empty trade table")
        pg_version = conn.info.server_version
    versions = dict(
        pg=f"{pg_version // 10000}.{pg_version % 10000}",
        redis=docker("exec", red, "redis-server", "--version").split()[2],
        node=call(["node", "--version"], env={"PATH": app["PATH"]}),
        python=sys.version.split()[0],
        django=call([sys.executable, "-m", "django", "--version"], env=app),
    )
    require(
        re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", versions["node"]) and int(versions["node"].split(".")[0][1:]) >= 20,
        "Node.js 20+ required",
    )
    return app, versions


def stop_worker(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def start_workers(
    stack: ExitStack, sockets: list[socket.socket], app: dict[str, str], plan: Plan
) -> Callable[[], bool]:
    workers: list[subprocess.Popen[bytes]] = []
    for sock in sockets:
        fd = sock.fileno()
        proc = subprocess.Popen(
            [sys.executable, "-c", SERVER, str(fd), str(plan.concurrency)],
            pass_fds=(fd,),
            cwd=ROOT,
            env=app,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(stop_worker, proc)
        workers.append(proc)

    def ready() -> bool:
        for proc, port in zip(workers, plan.ports, strict=True):
            require(proc.poll() is None, "Uvicorn process exited")
            http = HTTPConnection(HOST, port, timeout=2)
            try:
                http.request("GET", "/health/ready/")
                response = http.getresponse()
                response.read()
                if response.status != 200:
                    return False
            except (OSError, HTTPException):
                return False
            finally:
                http.close()
        return True

    wait_for(ready, "Lab readiness timeout")
    return ready


def validate_report(report: Report, rate: int, seconds: int, replicas: int) -> Report:
    """Keep the generator's measured denominator and check all SLO terms in the same series."""
    total = rate * seconds
    require(
        report["run"] == str(UUID(report["run"])) and datetime.fromisoformat(report["started"]).tzinfo is not None,
        "Invalid run identity",
    )
    require(
        (report["rate"], report["seconds"], report["replicas"], report["total"]) == (rate, seconds, replicas, total),
        "Unexpected test profile",
    )
    codes = report["codes"]
    unavailable = report.get("unavailable", {})
    require(
        isinstance(unavailable, dict)
        and unavailable.keys() <= {"uvicorn", "ingest_queue", "admission", "storage", "outbox", "audit", "unknown"}
        and all(type(count) is int and count >= 0 for count in unavailable.values())
        and sum(unavailable.values()) == codes.get("503", 0),
        "HTTP 503 source totals mismatch",
    )
    require(
        all(
            re.fullmatch(r"[1-5][0-9]{2}|client_limit|read_error|connection|contract", k) and type(v) is int and v >= 0
            for k, v in codes.items()
        ),
        "Invalid status totals",
    )
    n = report["success"]
    require(
        sum(codes.values()) == total
        and codes.get("201", 0) == n
        and 0 <= report["inside_window"] <= n
        and report["dispatched"] == total - codes.get("client_limit", 0),
        "Request accounting mismatch",
    )
    elapsed = report["elapsed"]
    require(
        math.isfinite(elapsed)
        and elapsed >= seconds
        and report["successful_rps"] == n / elapsed
        and report["error_rate"] == (total - n) / total,
        "Incorrect measurement denominator",
    )
    numeric = (
        "total",
        "dispatched",
        "success",
        "inside_window",
        "max_in_flight",
        "dispatch_p99_ms",
        "p50",
        "p95",
        "p99",
    )
    require(
        all(type(report[k]) is int or (not n and k in ("p50", "p95", "p99") and report[k] is None) for k in numeric),
        "Invalid statistics",
    )
    latency_ok = n > 0 and report["p95"] < 250 and report["p99"] < 500
    passed = report["successful_rps"] >= 300 and report["error_rate"] < 0.01 and latency_ok
    require(report["passed"] is passed, "Client SLO mismatch")
    result = {
        k: report[k] for k in (*numeric, "run", "started", "elapsed", "codes", "passed", "successful_rps", "error_rate")
    }
    result.update(
        rate=rate,
        seconds=seconds,
        unavailable=unavailable,
        replicas=replicas,
        tail_ms=(elapsed - seconds) * 1000,
        late_successes=n - report["inside_window"],
        inside_window_rps=report["inside_window"] / seconds,
        tail_only_shortfall=rate == 300 and n == total and latency_ok and not passed,
    )
    return result


def measure(app: dict[str, str], plan: Plan, rate: int, seconds: int) -> Report:
    client = {"PATH": app["PATH"], "INGEST_API_TOKENS": app["INGEST_API_TOKENS"], "NOVA_LOAD_LAB": "yes"}
    burst = plan.burst_size if rate >= 300 else 1
    if burst != 1:
        client["NOVA_LAB_BURST"] = str(burst)
    output = call(["node", "scripts/capacity.mjs", str(rate), str(seconds), *map(str, plan.ports)], env=client)
    raw = json.loads(output)
    require(raw.get("burst", 1) == burst, "Unexpected arrival pattern")
    report = validate_report(raw, rate, seconds, len(plan.ports))
    report["burst"] = burst
    with connect(app) as db:
        rows = db.execute(
            """
            SELECT count(*), count(d.trade_id) FROM trades_trade t
            LEFT JOIN trades_riskdecision d ON t.id=d.trade_id
            WHERE t.exchange_id='capacity-lab' AND t.trade_id LIKE %s
        """,
            (report["run"] + "-%",),
        ).fetchone()
    if rows is None:
        raise LabError("Missing row counts")
    report.update(
        rows={"trade": rows[0], "decision": rows[1]}, consistent=rows == (report["success"], report["success"])
    )
    return report


def snapshot(out: TextIO, plan: Plan, versions: dict[str, str], runs: dict[str, Report], complete: bool) -> bool:
    """Publish partial measurements too. A failed peak cannot be hidden by a faster later series."""
    peaks = [r for r in runs.values() if r["rate"] >= 300]

    def failed(name: str, r: Report) -> bool:
        return (
            not r["consistent"]
            or r["success"] != r["total"]
            or (r["rate"] >= 300 and not r["passed"])
            or (name != "warmup" and (r["p95"] >= 250 or r["p99"] >= 500))
        )

    failed_stages = [name for name, r in runs.items() if failed(name, r)]
    if plan.companion:
        failed_stages.extend(
            f"{name}.companion" for name, r in runs.items() if "companion" not in r or failed(name, r["companion"])
        )
    passed = complete and set(runs) == {name for name, _, _ in plan.stages()} and not failed_stages
    elapsed = sum(r["elapsed"] for r in peaks)
    success = sum(r["success"] for r in peaks)
    quota = Path("/sys/fs/cgroup/cpu.max")
    conditions = dict(
        **asdict(plan),
        host=HOST,
        server="asgi",
        pg_insert=True,
        access_audit=False,
        outbox=False,
        ingest_limit=200000,
        pool_waiting=16,
        pool_timeout=2,
        tls=False,
        cpumax=quota.read_text().strip() if quota.is_file() else None,
    )
    result = dict(
        complete=complete,
        passed=passed,
        failed_stages=failed_stages,
        versions=versions,
        schema=MIGRATIONS[-1],
        conditions=conditions,
        runs=runs,
        peak_summary=dict(
            success=success,
            total=sum(r["total"] for r in peaks),
            elapsed=elapsed,
            successful_rps=success / elapsed if elapsed else None,
            passed_series=[name for name, r in runs.items() if r["rate"] >= 300 and r["passed"]],
        ),
    )
    text = json.dumps(result, indent=2, allow_nan=False) + "\n"
    out.seek(0)
    out.write(text)
    out.truncate()
    out.flush()
    return passed


def launch(stack: ExitStack, plan: Plan) -> tuple[dict[str, str], dict[str, str], Callable[[], bool]]:
    listeners: list[socket.socket] = []
    for port in plan.ports:
        sock = stack.enter_context(socket.socket())
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen(2048)
        listeners.append(sock)
    app, versions = provision(stack, plan)
    return app, versions, start_workers(stack, listeners, app, plan)


def run(plan: Plan, out: TextIO) -> bool:
    runs: dict[str, Report] = {}
    with ExitStack() as stack:
        app, versions, ready = launch(stack, plan)
        probes = [ready]
        companion = None
        if plan.companion:
            reference = Plan(ports=COMPANION_PORTS)
            other, other_versions, other_ready = launch(stack, reference)
            require(versions == other_versions, "Companion version mismatch")
            probes.append(other_ready)
            executor = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            companion = (executor, other, reference)
        for name, rate, seconds in plan.stages():
            require(all(probe() for probe in probes), "Readiness check failed")
            pending = None
            if companion:
                executor, other, reference = companion
                pending = executor.submit(measure, other, reference, min(rate, 100), seconds)
            report = measure(app, plan, rate, seconds)
            if pending:
                report["companion"] = pending.result()
            runs[name] = report
            snapshot(out, plan, versions, runs, False)
            require(
                report["consistent"] and (not pending or report["companion"]["consistent"]),
                "Trade or RiskDecision count does not match 201 responses",
            )
            print(
                f"{name}: {report['success']}/{report['total']} ({report['successful_rps']} successful/s)", flush=True
            )
        require(all(probe() for probe in probes), "Final readiness check failed")
    return snapshot(out, plan, versions, runs, True)


def main(argv: list[str] | None = None) -> int:
    try:
        path, plan = parse(argv)
        with path.open("x", encoding="utf-8") as out:
            passed = run(plan, out)
        print("All stages passed" if passed else "Measurement complete. Acceptance criteria missed.")
        return 0
    except KeyboardInterrupt:
        print("Lab interrupted.", file=sys.stderr)
        return 130
    except FileExistsError:
        print("Choose a new output path.", file=sys.stderr)
    except LabError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, subprocess.SubprocessError, psycopg.Error, ValueError, KeyError, TypeError, IndexError):
        print(
            "Lab setup or measurement failed. Check Docker, images, available ports and local dependencies.",
            file=sys.stderr,
        )
    return 1


def interrupt(_signal: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    for variable in list(os.environ):
        if variable.startswith("PG"):
            os.environ.pop(variable)
    raise SystemExit(main())
