"""Run only against two new private Docker containers. Never accepts existing targets."""

import argparse
import hashlib
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import psycopg

IMAGE = "postgres:16-alpine@sha256:0cefaabd882e42bcb2a2f3dc56d3ce4770560ba62fd7f197f1a2e008fd5731ab"
DOCKER = ("docker", "--host=unix:///var/run/docker.sock")
ROOT = Path(__file__).resolve().parents[1]
COUNT = 128


def docker(*args: str, stdin: bytes | None = None) -> str:
    excluded = {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}
    local = {k: v for k, v in os.environ.items() if k not in excluded}
    result = subprocess.run([*DOCKER, *args], input=stdin, capture_output=True, timeout=60, check=True, env=local)
    return result.stdout.decode().strip()


def require(condition: object, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def wait_for(probe: Callable[[], bool], label: str) -> None:
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        if probe():
            return
        time.sleep(0.1)
    raise RuntimeError(f"timeout during {label}")


class Pair:
    """Only stop the immutable container IDs created and labelled in this invocation."""

    def __init__(self) -> None:
        self.name = f"nt-drill-{secrets.token_hex(6)}"
        self.label = f"novatrade.drill={self.name}"
        self.network: str | None = None
        self.ids: list[str] = []
        self.password = secrets.token_urlsafe(40)
        self.ports: dict[str, str] = {}

    def start(self, role: str) -> str:
        require(self.network and role in {"primary", "standby"}, "invalid drill topology")
        # The startup gate allows sending a random password over stdin into tmpfs only.
        name = f"{self.name}-{role}"
        launch = """
            chown postgres:postgres "$PGDATA" /run/nt
            chmod 0700 "$PGDATA" /run/nt
            while [ ! -f /run/nt/start ]; do sleep 0.1; done
            exec docker-entrypoint.sh postgres "$@"
        """
        options = ["-c", "wal_level=replica", "-c", "max_wal_senders=5"]
        if role == "standby":
            options += [
                "-c",
                "primary_conninfo=host=primary port=5432 user=postgres "
                "passfile=/run/nt/pgpass application_name=ntstandby",
            ]
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            local_port = available.getsockname()[1]
        cid = docker(
            "create",
            "--pull=never",
            "--name",
            name,
            "--label",
            self.label,
            "--network",
            self.network,
            "--network-alias",
            role,
            "--publish",
            f"127.0.0.1:{local_port}:5432",
            "--tmpfs",
            "/run/nt:rw,nosuid,nodev,noexec,size=1m",
            "--env",
            "POSTGRES_DB=drill",
            "--env",
            "POSTGRES_PASSWORD_FILE=/run/nt/password",
            "--env",
            "POSTGRES_HOST_AUTH_METHOD=scram-sha-256",
            "--entrypoint",
            "/bin/sh",
            IMAGE,
            "-ec",
            launch,
            "drill",
            *options,
        )
        self.ids.append(cid)
        docker("start", cid)
        binding = docker("port", cid, "5432/tcp")
        require(binding.startswith("127.0.0.1:"), "expected loopback-only port")
        self.ports[cid] = binding.split(":")[-1]
        docker(
            "exec",
            "-i",
            "--user",
            "postgres",
            cid,
            "sh",
            "-ec",
            "umask 077; cat > /run/nt/password; "
            'printf "primary:5432:replication:postgres:" > /run/nt/pgpass; '
            "cat /run/nt/password >> /run/nt/pgpass",
            stdin=(self.password + "\n").encode(),
        )
        return cid

    def connect(self, cid: str) -> psycopg.Connection[Any]:
        return psycopg.connect(
            host="127.0.0.1",
            port=self.ports[cid],
            user="postgres",
            password=self.password,
            dbname="drill",
            autocommit=True,
            connect_timeout=2,
        )

    def release(self, cid: str, *, standby: bool) -> None:
        docker("exec", "--user", "postgres", cid, "touch", "/run/nt/start")

        def ready() -> bool:
            try:
                with self.connect(cid) as db:
                    return db.execute("SELECT pg_is_in_recovery()").fetchone() == (standby,)
            except psycopg.OperationalError:
                return False

        wait_for(ready, "standby readiness" if standby else "primary readiness")

    def replicate(self, primary: str, standby: str) -> None:
        ip = docker("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", standby)
        require(bool(ip), "missing replica IP")
        docker(
            "exec",
            "--user",
            "postgres",
            "-i",
            primary,
            "sh",
            "-ec",
            'cat >> "$PGDATA/pg_hba.conf"; pg_ctl reload -D "$PGDATA"',
            stdin=f"\nhost replication postgres {ip}/32 scram-sha-256\n".encode(),
        )
        docker(
            "exec",
            "--user",
            "postgres",
            standby,
            "sh",
            "-ec",
            'pg_basebackup -D "$PGDATA" --checkpoint=fast -X stream -w '
            '-d "host=primary user=postgres passfile=/run/nt/pgpass"; touch "$PGDATA/standby.signal"',
        )
        self.release(standby, standby=True)

    def state(self, cid: str) -> str:
        require(cid in self.ids, "unknown drill container")
        template = (
            '{{.Id}} {{index .Config.Labels "novatrade.drill"}} {{.HostConfig.RestartPolicy.Name}} '
            "{{.State.Status}} {{.State.Running}}"
        )
        identity, label, restart, status, running = docker("container", "inspect", "--format", template, cid).split()
        require(identity == cid and label == self.name, "drill identity mismatch")
        require(restart == "no", "automatic restart invalidates fencing")
        require((status, running) in {("running", "true"), ("exited", "false"), ("created", "false")}, "unsafe state")
        return status

    def crash(self, cid: str) -> None:
        require(self.state(cid) == "running", "expected active primary")
        docker("kill", "--signal=KILL", cid)

    def cleanup(self) -> None:
        """Never delete by name or use a global prune, even on partial initialization."""
        errors: list[Exception] = []
        for cid in reversed(self.ids.copy()):
            try:
                self.state(cid)
                docker("container", "rm", "--force", "--volumes", cid)
                self.ids.remove(cid)
            except Exception as exc:
                errors.append(exc)
        if self.network and not self.ids:
            template = '{{.Id}} {{index .Labels "novatrade.drill"}}'
            actual = docker("network", "inspect", "--format", template, self.network)
            require(actual == f"{self.network} {self.name}", "drill network mismatch")
            docker("network", "rm", self.network)
            self.network = None
        if errors:
            raise ExceptionGroup("drill cleanup incomplete", errors)


def snapshot(db: psycopg.Connection[Any]) -> dict[str, object]:
    rows = db.execute("""
        SELECT jsonb_build_array(to_jsonb(t), to_jsonb(r))::text
          FROM trades_trade t JOIN trades_riskdecision r ON t.id = r.trade_id
         WHERE t.exchange_id = 'drill' AND t.trade_id <> 'promoted'
         ORDER BY t.trade_id
    """).fetchall()
    require(len(rows) == COUNT, "missing trade or audit row")
    digest = hashlib.sha256("\n".join(row[0] for row in rows).encode()).hexdigest()
    return {"rows": len(rows), "sha256": digest}


def detect_and_promote(
    pair: Pair, primary: str, standby: str, lsn: str, before: dict[str, object], armed: Event
) -> tuple[float, float]:
    """A single-host watchdog. Lost connectivity alone never authorizes promotion."""
    require(pair.state(primary) == "running", "primary missing before drill")
    armed.set()
    wait_for(lambda: pair.state(primary) == "exited", "fencing")
    fenced = time.perf_counter()
    require(pair.state(standby) == "running", "standby unavailable")
    with pair.connect(standby) as replica:
        status = replica.execute(
            "SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)
        ).fetchone()
        require(status == (True, True), "standby has not replayed the required WAL")
        require(snapshot(replica) == before, "fenced replica digest mismatch")
        require(pair.state(primary) == "exited", "primary fence lost")
        require(replica.execute("SELECT pg_promote(true, 15)").fetchone() == (True,), "promotion timed out")
        require(
            replica.execute("SELECT pg_is_in_recovery(), current_setting('transaction_read_only')").fetchone()
            == (False, "off"),
            "promotion did not make replica writable",
        )
    return fenced, time.perf_counter()


def exercise(pair: Pair) -> dict[str, object]:
    started_at = datetime.now(UTC).isoformat()
    # Do not inherit libpq redirections or credentials from a developer's shell.
    for key in tuple(os.environ):
        if key.startswith(("PG", "NOVA_")):
            del os.environ[key]
    pair.network = docker("network", "create", "--label", pair.label, pair.name)
    primary = pair.start("primary")
    pair.release(primary, standby=False)
    print("New primary ready", file=sys.stderr, flush=True)
    standby = pair.start("standby")
    hosts = "127.0.0.1,127.0.0.1"
    ports = f"{pair.ports[primary]},{pair.ports[standby]}"
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1",
        DJANGO_SETTINGS_MODULE="config.settings.test",
        TEST_DATABASE_ENGINE="postgresql",
        DATABASE_HOST=hosts,
        DATABASE_NAME="drill",
        DATABASE_USER="postgres",
        DATABASE_PASSWORD=pair.password,
        DATABASE_PORT=ports,
        INGEST_API_TOKENS="{}",
    )
    sys.path.insert(0, str(ROOT))
    import django

    django.setup()
    os.environ.pop("DATABASE_PASSWORD", None)
    from django.core.management import call_command
    from django.db import OperationalError, connection

    from trades.schemas.requests import TradeSchemaIn
    from trades.services.ingest_trade import IngestTradeService

    require(
        connection.settings_dict["PORT"] == ports
        and connection.settings_dict["NAME"] == "drill"
        and connection.settings_dict["HOST"] == hosts,
        "unexpected Django connection",
    )
    connection.settings_dict["OPTIONS"].update(target_session_attrs="read-write", connect_timeout=2)
    call_command("migrate", interactive=False, verbosity=0)
    with pair.connect(primary) as source:
        migrations = [
            r[0]
            for r in source.execute("SELECT name FROM django_migrations WHERE app = 'trades' ORDER BY name").fetchall()
        ]
        version_row = source.execute("SHOW server_version").fetchone()
        if version_row is None:
            raise RuntimeError("missing PostgreSQL version")
        version = str(version_row[0])
    pair.replicate(primary, standby)
    print("New standby in recovery", file=sys.stderr, flush=True)

    def payload(event: str, price: str) -> TradeSchemaIn:
        return TradeSchemaIn.model_validate(
            dict(
                symbol="SOL/USDC",
                side="BUY",
                price=price,
                quantity="10001.000000001",
                exchange_id="drill",
                trade_id=event,
            )
        )

    def stream_active() -> bool:
        with pair.connect(primary) as source:
            return source.execute("""
                SELECT state FROM pg_stat_replication WHERE application_name='ntstandby'
            """).fetchone() == ("streaming",)

    wait_for(stream_active, "physical WAL streaming")
    service = IngestTradeService()
    with redirect_stdout(io.StringIO()):
        for index in range(COUNT):
            _, created = service.persist(payload(f"seed-{index}", f"{index + 1}.000000001"))
            require(created, "seed was not inserted")
    require(str(connection.connection.info.port) == pair.ports[primary], "Django did not select primary")
    with pair.connect(primary) as source:
        before = snapshot(source)
        flush = source.execute("SELECT pg_current_wal_flush_lsn()::text").fetchone()
        if flush is None:
            raise RuntimeError("missing WAL flush position")
        lsn = str(flush[0])
    with pair.connect(standby) as replica:
        wait_for(
            lambda: replica.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone() == (True,),
            "replica catch-up",
        )
        pre = snapshot(replica)
        require(pre == before, "pre-failure digest mismatch")
    print("Confirmed streamed records and decisions", file=sys.stderr, flush=True)
    armed = Event()
    attempts = 0
    with ThreadPoolExecutor(max_workers=1) as executor, redirect_stdout(io.StringIO()):
        watchdog = executor.submit(detect_and_promote, pair, primary, standby, lsn, before, armed)
        wait_for(lambda: armed.is_set() or watchdog.done(), "watchdog startup")
        if watchdog.done():
            watchdog.result()
            raise RuntimeError("watchdog exited before crash")
        start = time.perf_counter()
        pair.crash(primary)

        def write() -> bool:
            nonlocal attempts
            if watchdog.done():
                watchdog.result()
            attempts += 1
            try:
                _, created = service.persist(payload("promoted", "91.000000003"))
            except OperationalError:
                # Discard the original dead session and let libpq discover a writable host on reconnect.
                connection.close()
                return False
            require(created, "first new write rejected")
            require(str(connection.connection.info.port) == pair.ports[standby], "Django did not select promoted node")
            return True

        wait_for(write, "automatic client reconnection")
        committed = time.perf_counter()
        fenced, writable = watchdog.result()
        _, replay_created = service.persist(payload("seed-0", "1.000000001"))
        require(not replay_created, "unexpected duplicate")
        _, duplicate = service.persist(payload("promoted", "91.000000003"))
        require(not duplicate, "duplicate on promoted node")
    connection.close()
    with pair.connect(standby) as promoted:
        after = snapshot(promoted)
        require(after == before, "post-failure digest mismatch")
        totals = promoted.execute(
            "SELECT (SELECT count(*) FROM trades_trade),(SELECT count(*) FROM trades_riskdecision)"
        ).fetchone()
        if totals is None or totals != (COUNT + 1, COUNT + 1):
            raise RuntimeError("post-failure trade or audit count mismatch")
    return {
        "started_utc": started_at,
        "image": IMAGE,
        "server_version": version,
        "migrations": migrations,
        "streaming": True,
        "replication": "asynchronous",
        "routing": "libpq target_session_attrs=read-write",
        "write_attempts": attempts,
        "caught_up_to": lsn,
        "primary_before": before,
        "standby_before": pre,
        "promoted_after": after,
        "fenced_ms": round((fenced - start) * 1000, 3),
        "writable_ms": round((writable - start) * 1000, 3),
        "first_django_commit_ms": round((committed - start) * 1000, 3),
        "replay_created": replay_created,
        "promoted_replay_created": duplicate,
        "trade_count": totals[0],
        "decision_count": totals[1],
        "drill": pair.name,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new-isolated-pair", action="store_true", required=True)
    parser.parse_args()
    pair = Pair()
    try:
        report = exercise(pair)
    finally:
        pair.cleanup()
    report["stopped"] = True
    report["removed"] = True
    print(json.dumps(report, indent=2))
