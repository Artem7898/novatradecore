"""Exercise enrolled HTTPS fills, PostgreSQL, Redis Streams and event_worker in isolation."""

import argparse
import json
import math
import socket
import ssl
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from decimal import Decimal
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.capacity_lab import HOST, MIGRATIONS, ROOT, Plan, connect, provision, require, stop_worker, wait_for


def payload(index: int, start: int) -> dict[str, object]:
    sell = index % 2
    stamp = start + index // 5
    return {
        "symbol": "SOL/USDC",
        "exchange_id": "simulation",
        "trade_id": str(index),
        "price": str(100 + sell),
        "quantity": "1",
        "side": "SELL" if sell else "BUY",
        "fill": {
            "before": str(sell),
            "after": str(1 - sell),
            "fee_quote": "0.1",
            "timestamp_s": stamp,
            "fx_timestamp_s": stamp,
            "fx_source": "synthetic",
            "fx_usd": "1",
            "equity_before_usd": "10000",
            "equity_after_usd": "10000",
        },
    }


def launch(stack: ExitStack, app: dict[str, str], directory: Path) -> HTTPSConnection:
    policy = directory / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "exchanges": {"simulation": {"account": "spot", "tenant": "lab", "method": "FIFO"}},
                "limits": json.loads((ROOT / "infra/risk/limits-v2.0.0.json").read_text()),
                "history": json.loads((ROOT / "infra/risk/revisions.json").read_text()),
            }
        )
    )
    app.update(
        NOVA_OUTBOX_ENABLED="true",
        NOVA_ACCESS_AUDIT="true",
        NOVA_FILL_POLICY_FILE=str(policy),
        NOVA_ACCESS_POLICY=json.dumps(
            {
                "tenants": {"lab": {"exchanges": ["simulation"], "limit": 200000}},
                "clients": {"local-ingestor": {"tenant": "lab", "scopes": ["trades:write"]}},
            }
        ),
    )
    key, cert = directory / "key.pem", directory / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            f"subjectAltName=IP:{HOST}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    sock = stack.enter_context(socket.socket())
    sock.bind((HOST, 0))
    fd, port = sock.fileno(), sock.getsockname()[1]
    processes = []
    for command, fds in (
        (["manage.py", "event_worker"], ()),
        (
            [
                "-m",
                "uvicorn",
                "config.asgi:application",
                "--fd",
                str(fd),
                "--ssl-keyfile",
                str(key),
                "--ssl-certfile",
                str(cert),
            ],
            (fd,),
        ),
    ):
        proc = subprocess.Popen(
            [sys.executable, *command],
            cwd=ROOT,
            env=app,
            pass_fds=fds,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(stop_worker, proc)
        processes.append(proc)
    ctx = ssl.create_default_context(cafile=str(cert))

    def ready():
        require(all(p.poll() is None for p in processes), "Lab process exited")
        probe = HTTPSConnection(HOST, port, timeout=3, context=ctx)
        try:
            probe.request("GET", "/health/ready/")
            return probe.getresponse().status == 200
        except ConnectionRefusedError:
            return False
        finally:
            probe.close()

    wait_for(ready, "HTTPS startup timeout")
    client = HTTPSConnection(HOST, port, timeout=5, context=ctx)
    stack.callback(client.close)
    return client


def run(seconds: int) -> dict[str, object]:
    require(2 <= seconds <= 3600 and seconds % 2 == 0, "Use an even duration between 2 and 3600 seconds")
    count = seconds * 5
    with ExitStack() as stack:
        env, versions = provision(stack, Plan())
        client = launch(stack, env, Path(stack.enter_context(TemporaryDirectory())))
        token = json.loads(env["INGEST_API_TOKENS"])["local-ingestor"]
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        start = datetime.now(UTC)
        clock = time.monotonic()
        latencies = []
        repeats = 0
        for i in range(count):
            due = clock + i / 5
            time.sleep(max(0, due - time.monotonic()))
            body = json.dumps(payload(i, int(start.timestamp())))
            for status in [201, 200] if (i + 1) % 20 == 0 else [201]:
                client.request("POST", "/api/v1/trades/ingest/", body, headers)
                response = client.getresponse()
                require(response.status == status, f"Unexpected status {response.status} for fill {i}")
                result = json.loads(response.read())
                if status == 201:
                    original = result["id"]
                    latencies.append((time.monotonic() - due) * 1000)
                else:
                    require(original == result["id"], "Replay changed trade id")
                    repeats += 1
        elapsed = time.monotonic() - clock
        with connect(env) as db:
            db.autocommit = True
            wait_for(
                lambda: db.execute("SELECT count(*) FROM trades_outboxevent WHERE state='done'").fetchone() == (count,),
                "Outbox drain timeout",
            )
            drain = time.monotonic() - clock - elapsed
            joined, breaches = db.execute("""
                SELECT count(*), count(*) FILTER (WHERE f.decision->'post'->>'action'='breach')
                FROM trades_trade t
                JOIN trades_riskdecision r ON r.trade_id=t.id
                JOIN trades_fillrecord f ON f.trade_id=t.id
                JOIN trades_ledgerentry e ON e.id=f.entry_id AND e.event_id='trade:' || t.id::text
                JOIN trades_outboxevent o ON o.payload->>'trade_id'=t.id::text
                JOIN trades_eventnotification n ON n.event_id=o.event_id
            """).fetchone()
            require(joined == count and breaches == count - 3, "Trade, risk or delivery mismatch")
            position = db.execute("SELECT quantity,cost,realized FROM trades_position").fetchall()
            require(position == [(0, 0, Decimal("0.4") * count)], "Accounting mismatch")
            require(db.execute("SELECT sequence FROM trades_shadowstate").fetchall() == [(count,)], "State mismatch")
            require(
                db.execute("SELECT count(*) FROM trades_accessrecord").fetchone() == (count + repeats,),
                "Audit mismatch",
            )
        latencies.sort()
        return dict(
            start=start.isoformat(),
            schema=MIGRATIONS[-1],
            versions=versions,
            seconds=seconds,
            scheduled_per_second=5,
            elapsed_s=round(elapsed, 3),
            drain_s=round(drain, 3),
            created=count,
            replays=repeats,
            joined=joined,
            post_breaches=breaches,
            realized_usd=str(position[0][2]),
            closing_units="0",
            latency_ms={f"p{q}": round(latencies[math.ceil(q * count / 100) - 1], 2) for q in (50, 95, 99)},
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=300)
    print(json.dumps(run(parser.parse_args().seconds), indent=2))
