"""Signed HTTPS notifications. Claim and finalize in the database around a single POST."""

import hmac
import json
import os
import re
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit
from uuid import UUID

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from trades.models import EventNotification, WebhookDelivery
from trades.telemetry import span

_KINDS = ("risk.high", "trade.conflict")
_MAX_ATTEMPTS = 5
_LEASE = timedelta(seconds=90)


@dataclass(frozen=True)
class _Endpoint:
    host: str
    port: int
    path: str = field(repr=False)
    secret: bytes = field(repr=False)


def _endpoint() -> _Endpoint:
    if os.getenv("NOVA_WEBHOOK_ENABLED") != "true":
        raise ValueError("webhook_disabled")
    url = os.getenv("NOVA_WEBHOOK_URL", "")
    secret = os.getenv("NOVA_WEBHOOK_SECRET", "")
    if not re.fullmatch(r"[!-~]{32,512}", secret):
        raise ValueError("invalid_webhook_secret")
    try:
        if not re.fullmatch(r"[!-~]{1,2048}", url) or any(char in url for char in ("?", "#", "\\")):
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.port == 0:
            raise ValueError
        if "@" in parsed.netloc or "%" in parsed.netloc or parsed.netloc.endswith(":") or parsed.path.startswith("//"):
            raise ValueError
        return _Endpoint(parsed.hostname, parsed.port or 443, parsed.path or "/", secret.encode("ascii"))
    except ValueError:
        raise ValueError("invalid_webhook_url") from None


def _body(event: EventNotification) -> bytes:
    # Never forward arbitrary fields from stored events, e.g. trace data or private identifiers.
    payload = event.payload
    if type(payload) is not dict:
        raise ValueError("invalid_event")
    trade_id, high, score = payload.get("trade_id"), payload.get("is_high_risk"), payload.get("risk_score")
    if not isinstance(trade_id, str) or type(high) is not bool or not isinstance(score, str):
        raise ValueError("invalid_event")
    if (event.kind == "risk.high" and not high) or not re.fullmatch(
        r"(?:100(?:\.0{1,2})?|[0-9]{1,2}(?:\.[0-9]{1,2})?)", score
    ):
        raise ValueError("invalid_event")
    message = {
        "event_id": str(event.event_id),
        "kind": event.kind,
        "created_at": event.created_at.astimezone(UTC).isoformat(),
        "payload": {"trade_id": str(UUID(trade_id)), "is_high_risk": high, "risk_score": score},
    }
    return json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _send(endpoint: _Endpoint, event: EventNotification) -> tuple[str, bool]:
    """Return a bounded reason and whether a failure can be retried."""
    try:
        body = _body(event)
    except ValueError:
        return "invalid_event", False
    stamp = str(int(timezone.now().timestamp()))
    mac = hmac.digest(endpoint.secret, stamp.encode("ascii") + b"." + body, "sha256")
    headers = {
        "Content-Type": "application/json",
        "Idempotency-Key": str(event.event_id),
        "X-Nova-Timestamp": stamp,
        "X-Nova-Signature": "v1=" + mac.hex(),
    }
    try:
        client = HTTPSConnection(endpoint.host, endpoint.port, timeout=5, context=ssl.create_default_context())
        try:
            client.request("POST", endpoint.path, body=body, headers=headers)
            status = client.getresponse().status
        finally:
            client.close()
    except (OSError, HTTPException, UnicodeError):
        return "transport_error", True
    if 200 <= status < 300:
        return "", False
    return f"http_{status}", status in (408, 425, 429) or 500 <= status < 600


def _eligible(retry_failed: bool, now: datetime) -> Q:
    if retry_failed:
        return Q(webhook_delivery__state="failed")
    return Q(webhook_delivery__isnull=True) | Q(
        webhook_delivery__state__in=("retry", "sending"), webhook_delivery__next_attempt_at__lte=now
    )


@transaction.atomic(durable=True)
def _claim(
    event_id: UUID, retry_failed: bool, expected_attempts: int | None
) -> tuple[EventNotification, WebhookDelivery] | None:
    # Lock the inbox row first. It exists even before the first delivery row.
    event = (
        EventNotification.objects.select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
        .filter(event_id=event_id, kind__in=_KINDS)
        .first()
    )
    if event is None:
        return None
    now = timezone.now()
    row = WebhookDelivery.objects.select_for_update().filter(event=event).first()
    if (row.attempts if row else None) != expected_attempts:
        return None
    if row is None:
        if retry_failed:
            return None
        row = WebhookDelivery(event=event, attempts=0, cycle_attempt=0)
    elif retry_failed:
        if row.state != "failed":
            return None
        row.cycle_attempt = 0
    elif row.state not in ("retry", "sending") or row.next_attempt_at is None or row.next_attempt_at > now:
        return None
    elif row.cycle_attempt >= _MAX_ATTEMPTS:
        row.state = "failed"
        row.next_attempt_at = None
        row.last_error = "lease_expired"
        row.save(update_fields=["state", "next_attempt_at", "last_error"])
        return event, row
    row.attempts += 1
    row.cycle_attempt += 1
    row.last_attempt_at = now
    row.next_attempt_at = now + _LEASE
    row.state = "sending"
    row.save()
    return event, row


def _finish(delivery: WebhookDelivery, error: str, transient: bool) -> str:
    now = timezone.now()
    retry = transient and delivery.cycle_attempt < _MAX_ATTEMPTS
    state = "sent" if not error else "retry" if retry else "failed"
    # A late response from an expired lease must never overwrite a newer attempt.
    changed = WebhookDelivery.objects.filter(pk=delivery.pk, state="sending", attempts=delivery.attempts).update(
        state=state,
        last_error=error,
        delivered_at=None if error else now,
        next_attempt_at=now + timedelta(seconds=30 * 2 ** (delivery.cycle_attempt - 1)) if retry else None,
    )
    return state if changed else "skipped"


def deliver(*, send: bool = False, retry_failed: bool = False, limit: int = 25) -> dict[str, int | bool]:
    """Consider a bounded batch once. The default is a database-only preview."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid_webhook_limit")
    endpoint = _endpoint() if send else None
    ids = list(
        EventNotification.objects.filter(_eligible(retry_failed, timezone.now()), kind__in=_KINDS)
        .order_by("created_at", "event_id")
        .values_list("event_id", "webhook_delivery__attempts")[:limit]
    )
    counts = {"sent": 0, "failed": 0, "retry": 0, "skipped": 0}
    if endpoint is not None:
        for event_id, expected_attempts in ids:
            claim = _claim(event_id, retry_failed, expected_attempts)
            if claim is None:
                counts["skipped"] += 1
                continue
            event, delivery = claim
            if delivery.state == "failed":
                counts["failed"] += 1
                continue
            with span("webhook", correlation=event.correlation_id, traceparent=event.traceparent):
                counts[_finish(delivery, *_send(endpoint, event))] += 1
    return {"dry_run": not send, "candidates": len(ids), **counts}
