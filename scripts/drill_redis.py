"""Crash disposable Redis processes and check recovery from AOF and the PostgreSQL outbox."""

import argparse
import json
import secrets
import sys
import time
from contextlib import ExitStack

from redis import Redis
from redis.exceptions import RedisError

from scripts.capacity_lab import HOST, Plan, call, connect, docker, provision, require, start_container, wait_for

# A single unacknowledged stream pointer is present at the time of the crash.
SEED = """
from trades.services.events import broker, publish_one, stream_key
from trades.schemas.requests import TradeSchemaIn
from trades.services.ingest_trade import IngestTradeService
data = TradeSchemaIn.model_validate(dict(exchange_id='drill', symbol='SOL/USDC', side='BUY',
                                       price='101', quantity='1', trade_id=stream_key()))
trade, created = IngestTradeService().persist(data)
if not created or not publish_one(broker()):
    raise RuntimeError('unable to seed delivery')
"""


def exercise(env: dict[str, str], *, persistent: bool) -> dict[str, object]:
    name = "nt_recovery_" + secrets.token_hex(8)
    password = secrets.token_hex(32)
    with ExitStack() as stack:
        # Only the first Redis process is killed. The container supervisor starts a replacement.
        cid, port = start_container(
            stack,
            name,
            "redis",
            6379,
            "while [ ! -f /run/nt/ready ]; do sleep 0.1; done; "
            "docker-entrypoint.sh redis-server /run/nt/config & child=$!; "
            'echo "$child" > /run/nt/pid; wait "$child" || true; '
            "exec docker-entrypoint.sh redis-server /run/nt/config",
        )
        mode = "yes" if persistent else "no"
        docker(
            "exec",
            "-i",
            cid,
            "sh",
            "-ec",
            "umask 077; cat > /run/nt/config; chown redis:redis /run/nt/config; touch /run/nt/ready",
            stdin=f'requirepass {password}\nsave ""\nappendonly {mode}\nappendfsync always\n',
        )
        url = f"redis://:{password}@{HOST}:{port}/0"
        client = stack.enter_context(Redis.from_url(url, decode_responses=True, socket_timeout=2))
        app = dict(
            env,
            NOVA_OUTBOX_ENABLED="true",
            NOVA_OUTBOX_REDIS_URL=url,
            NOVA_OUTBOX_ACK_SECONDS="2",
            NOVA_OUTBOX_NAMESPACE=name,
        )

        def restarted(previous: str = "") -> bool:
            try:
                return client.info("server")["run_id"] != previous and bool(client.ping())
            except RedisError:
                return False

        wait_for(restarted, "Redis startup timeout")
        previous = client.info("server")["run_id"]
        key = f"{name}:notifications:v1"
        call([sys.executable, "manage.py", "shell", "-c", SEED], env=app)
        entries = client.xrange(key)
        require(len(entries) == 1, "unexpected stream size")
        event_id = entries[0][1]["event_id"]
        client.set("drill-counter", "17", ex=120)
        label = docker("inspect", "--format", '{{index .Config.Labels "novatrade.capacity"}}', cid)
        require(label == name, "unrelated container")
        start = time.monotonic()
        docker("exec", cid, "sh", "-ec", 'kill -KILL "$(cat /run/nt/pid)"')
        wait_for(lambda: restarted(previous), "Redis recovery timeout")
        ready = time.monotonic()
        require(client.xrange(key) == (entries if persistent else []), "unexpected state after restart")
        require(client.get("drill-counter") == ("17" if persistent else None), "counter recovery mismatch")
        if not persistent:
            time.sleep(2.1)  # Wait for normal outbox redelivery, without modifying the source row.
        for _ in range(2):
            call([sys.executable, "manage.py", "event_worker", "--once"], env=app)
        with connect(app) as db:
            row = db.execute(
                """
                SELECT o.state, o.attempts, count(n.event_id)
                FROM trades_outboxevent o LEFT JOIN trades_eventnotification n USING (event_id)
                WHERE o.event_id=%s GROUP BY o.state, o.attempts
            """,
                (event_id,),
            ).fetchone()
        require(row is not None and row[0] == "done" and row[2] == 1, "lost or duplicated notification")
        require(persistent or row[1] == 2, "missing redelivery")
        require(client.xlen(key) == 0, "stream not drained")
        return dict(
            appendonly=persistent,
            redis_ready_ms=round((ready - start) * 1000, 2),
            attempts=row[1],
            inbox_rows=row[2],
            state=row[0],
            stream_restored=persistent,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new-isolated-stack", action="store_true", required=True)
    parser.parse_args()
    with ExitStack() as stack:
        env, versions = provision(stack, Plan())
        results = [exercise(env, persistent=mode) for mode in (True, False)]
    print(json.dumps(dict(versions=versions, results=results), indent=2))
