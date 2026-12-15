# High-risk and conflict webhooks

The [delivery worker](../trades/services/webhooks.py) sends one HTTPS POST per
attempt for `risk.high` and `trade.conflict` notifications. It ignores
`trade.accepted`. Trade ingestion does not wait for the receiving service.

## Set up the worker

1. Apply the migrations with `python manage.py migrate`. Migration
   `0008_hooks` creates a separate delivery record keyed by notification UUID.
2. For new events, enable the outbox with `NOVA_OUTBOX_ENABLED=true`, configure
   its Redis stream and run `python manage.py event_worker`. The webhook
   command reads the resulting PostgreSQL `EventNotification` rows.
3. Preview the pending batch. The preview includes existing eligible
   notifications, even those created before webhooks were enabled.

```bash
python manage.py deliver_webhooks --limit 25
```

The default is a dry run. It counts eligible rows without writing to the
database, resolving a hostname or making an HTTP request. The batch limit
defaults to 25 and accepts integers from 1 to 100.

For delivery, supply these environment variables to the webhook worker.

| Setting | Value |
|---|---|
| `NOVA_WEBHOOK_ENABLED` | Exactly `true` |
| `NOVA_WEBHOOK_URL` | One operator-controlled HTTPS endpoint. Omit user info, query strings, fragments and credentials. |
| `NOVA_WEBHOOK_SECRET` | Inject a unique, high-entropy key using a secret manager. Use 32–512 printable ASCII characters without spaces. |

After checking the pending count and configuring the receiver, run a batch
with `python manage.py deliver_webhooks --send --limit 25`. Schedule this
command periodically for ongoing delivery and due retries. The worker verifies
server certificates and hostnames, uses a five-second socket timeout and
never follows redirects. Events cannot set the destination.

## Signed request

The UTF-8 JSON body includes the event UUID, event type, creation timestamp,
internal trade UUID, original risk flag and score. A conflict notification
describes the stored trade. Incoming conflicting values are excluded.

```json
{
  "event_id": "8acb1dde-618e-54aa-b51c-cec8b4de7b62",
  "kind": "risk.high",
  "created_at": "2026-12-15T15:30:00+00:00",
  "payload": {
    "trade_id": "a13d49fc-c356-4a2a-b699-ec23199fb94d",
    "is_high_risk": true,
    "risk_score": "91.25"
  }
}
```

`Idempotency-Key` contains the event UUID. `X-Nova-Timestamp` contains Unix
seconds for this attempt. `X-Nova-Signature` contains `v1=` followed by a
lowercase hex HMAC-SHA256 digest. Verify the original request bytes before
parsing JSON. The following receiver example allows five minutes of clock skew.

```python
import hmac
import time


def valid_signature(raw_body: bytes, stamp: str, signature: str, key: bytes) -> bool:
    if not (stamp.isascii() and stamp.isdigit() and 1 <= len(stamp) <= 12):
        return False
    if abs(int(time.time()) - int(stamp)) > 300 or not signature.isascii():
        return False
    signed = stamp.encode("ascii") + b"." + raw_body
    expected = "v1=" + hmac.digest(key, signed, "sha256").hex()
    return hmac.compare_digest(expected, signature)
```

Check that the verified body's `event_id` matches `Idempotency-Key`. Store
that UUID under a unique constraint in the same transaction as the receiver's
business update. Return a 2xx response after committing, including when the
same event was already applied. A lost acknowledgement can cause a repeated
POST with the same event ID.

## Delivery state and recovery

Each claim records the lifetime attempt count and a 90-second lease before
the network call. PostgreSQL workers skip locked events. An expired lease
makes a crashed attempt eligible again, subject to the five-attempt budget.
A late response cannot replace the result of a newer attempt.

| Result | Next action |
|---|---|
| HTTP 2xx | Mark `sent` and record the delivery time. |
| Transport failure, HTTP 408, 425, 429 or 5xx | Retry after 30, 60, 120 and 240 seconds. A fifth failure sets `failed`. |
| Other HTTP responses, including redirects, or invalid event data | Mark `failed` immediately. |

The command reports `dry_run`, `candidates`, `sent`, `retry`, `failed` and
`skipped` counts. Review those counts even when the command exits normally.
The database stores a bounded reason such as `http_503` or `transport_error`.
Response bodies, endpoint credentials and exception messages are excluded.

After correcting a permanent failure, preview terminal failures with
`python manage.py deliver_webhooks --retry-failed --limit 10`. Add `--send`
to start a fresh retry budget for those failures. Lifetime attempts remain
recorded. Successful deliveries, pending events and active retries are excluded.

The isolated tests replace the HTTPS client. Run
`python -m pytest tests/test_webhooks.py --no-cov` with PostgreSQL to include
the concurrent-worker test.
