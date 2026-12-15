"""Worker tests use a fake HTTPS transport for every case, including dry runs."""

import hashlib
import hmac
import json
import ssl
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone

from trades.models import EventNotification, WebhookDelivery
from trades.services.webhooks import deliver

pytestmark = pytest.mark.django_db
_TEST_KEY = "test-only-" * 5
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def https(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    monkeypatch.setenv("NOVA_WEBHOOK_ENABLED", "true")
    monkeypatch.setenv("NOVA_WEBHOOK_URL", "https://alerts.example.invalid/receive")
    monkeypatch.setenv("NOVA_WEBHOOK_SECRET", _TEST_KEY)
    with patch("trades.services.webhooks.HTTPSConnection") as transport:
        transport.return_value.getresponse.return_value.status = 204
        yield transport


def _notify(kind: str = "risk.high") -> EventNotification:
    return EventNotification.objects.create(
        kind=kind,
        payload={
            "trade_id": str(uuid4()),
            "is_high_risk": kind == "risk.high",
            "risk_score": "91.25",
            "url": "https://other.invalid",
            "notes": "not for export",
        },
        correlation_id="private-context",
        traceparent="00-" + "1" * 32 + "-" + "2" * 16 + "-01",
    )


def _command(*flags: str) -> dict[str, object]:
    out = StringIO()
    call_command("deliver_webhooks", *flags, stdout=out)
    return json.loads(out.getvalue())


def test_safe_preview_and_explicit_enable(https: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    _notify()
    _notify("trade.conflict")
    _notify("trade.accepted")
    monkeypatch.delenv("NOVA_WEBHOOK_ENABLED")
    assert _command()["candidates"] == 2
    assert _command("--limit", "1")["candidates"] == 1
    assert _command("--retry-failed")["candidates"] == 0
    with pytest.raises(CommandError, match="webhook_disabled"):
        _command("--send")
    assert not WebhookDelivery.objects.exists()
    https.assert_not_called()


@pytest.mark.parametrize("limit", ["0", "101", "-1"])
def test_invalid_limit(limit: str, https: MagicMock) -> None:
    with pytest.raises(CommandError, match="invalid_webhook_limit"):
        _command("--send", "--limit", limit)
    https.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://alerts.invalid/",
        "https:///missing",
        "https://user:password@alerts.invalid",
        "https://user@alerts.invalid/",
        "https://alerts.invalid/?token=private",
        "https://alerts.invalid/#secret",
        "https://alerts.invalid:70000",
        "https://alerts.invalid:0",
        "https://alerts.invalid/\n",
        "https://alerts.invalid\\other",
        "https://alerts.invalid//other",
    ],
)
def test_only_fixed_clean_https_endpoint(url: str, https: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOVA_WEBHOOK_URL", url)
    with pytest.raises(CommandError, match="^invalid_webhook_url$"):
        _command("--send")
    https.assert_not_called()


def test_short_secret(https: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOVA_WEBHOOK_SECRET", "short")
    with pytest.raises(CommandError, match="^invalid_webhook_secret$"):
        _command("--send")
    https.assert_not_called()


def test_signed_limited_batch_filters_and_deduplicates(https: MagicMock) -> None:
    risk = _notify()
    conflict = _notify("trade.conflict")
    _notify("trade.accepted")
    with patch("trades.services.webhooks.timezone.now", return_value=_NOW):
        assert _command("--send", "--limit", "1")["sent"] == 1
        assert _command("--send")["sent"] == 1
        assert _command("--send")["candidates"] == 0
        assert _command("--send", "--retry-failed")["candidates"] == 0
    assert https.call_count == https.return_value.close.call_count == 2
    assert https.call_args.args == ("alerts.example.invalid", 443)
    context = https.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    seen: set[str] = set()
    for call in https.return_value.request.call_args_list:
        assert call.args == ("POST", "/receive")
        body = call.kwargs["body"]
        headers = call.kwargs["headers"]
        message = json.loads(body)
        assert set(message) == {"event_id", "kind", "payload", "created_at"}
        assert set(message["payload"]) == {"trade_id", "risk_score", "is_high_risk"}
        assert message["event_id"] == headers["Idempotency-Key"]
        seen.add(message["event_id"])
        stamp = headers["X-Nova-Timestamp"]
        assert int(stamp) == int(_NOW.timestamp())
        mac = hmac.new(_TEST_KEY.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        assert headers["X-Nova-Signature"] == "v1=" + mac
    assert seen == {str(risk.event_id), str(conflict.event_id)}
    assert WebhookDelivery.objects.filter(state="sent", attempts=1, delivered_at=_NOW).count() == 2


def test_retry_backoff_and_explicit_failure_restart(https: MagicMock) -> None:
    event = _notify()
    https.return_value.getresponse.return_value.status = 503
    now = _NOW
    for attempt, seconds in enumerate((30, 60, 120, 240), 1):
        with patch("trades.services.webhooks.timezone.now", return_value=now):
            assert deliver(send=True)["retry"] == 1
            assert deliver(send=True)["candidates"] == 0
            assert deliver(send=True, retry_failed=True)["candidates"] == 0
        row = WebhookDelivery.objects.get(pk=event.event_id)
        now += timedelta(seconds=seconds)
        assert row.next_attempt_at == now and row.attempts == attempt and row.last_error == "http_503"
    with patch("trades.services.webhooks.timezone.now", return_value=now):
        assert deliver(send=True)["failed"] == 1
    assert _command("--send")["candidates"] == 0
    assert _command("--retry-failed")["candidates"] == 1
    _notify()
    https.return_value.getresponse.return_value.status = 200
    assert _command("--send", "--retry-failed")["sent"] == 1
    row = WebhookDelivery.objects.get(pk=event.event_id)
    assert row.attempts == 6 and row.cycle_attempt == 1 and row.state == "sent" and not row.last_error
    assert row.next_attempt_at is None
    assert _command()["candidates"] == 1


@pytest.mark.parametrize(
    ("status", "expected"), [(301, "failed"), (307, "failed"), (401, "failed"), (408, "retry"), (429, "retry")]
)
def test_retry_classification_without_redirects(status: int, expected: str, https: MagicMock) -> None:
    _notify()
    https.return_value.getresponse.return_value.status = status
    assert deliver(send=True)[expected] == 1
    https.return_value.request.assert_called_once()
    https.return_value.close.assert_called_once()


def test_timeout_is_sanitized(https: MagicMock) -> None:
    _notify()
    https.return_value.request.side_effect = TimeoutError("private diagnostics")
    assert _command("--send")["retry"] == 1
    assert WebhookDelivery.objects.get().last_error == "transport_error"
    https.return_value.close.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_http_outside_transaction_and_lease_recovery(https: MagicMock) -> None:
    event = _notify()

    def interrupted_request(*args: object, **kwargs: object) -> None:
        assert not connection.in_atomic_block
        assert WebhookDelivery.objects.get().state == "sending"
        assert deliver(send=True)["candidates"] == 0
        raise RuntimeError("simulated process interruption")

    https.return_value.request.side_effect = interrupted_request
    with pytest.raises(RuntimeError, match="interruption"):
        deliver(send=True)
    https.return_value.request.side_effect = None
    assert deliver(send=True)["candidates"] == 0
    WebhookDelivery.objects.filter(event=event).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
    assert deliver(send=True)["sent"] == 1
    assert WebhookDelivery.objects.get().attempts == 2
    assert len({call.kwargs["headers"]["Idempotency-Key"] for call in https.return_value.request.call_args_list}) == 1


def test_expired_last_lease_stops_without_extra_request(https: MagicMock) -> None:
    event = _notify()
    WebhookDelivery.objects.create(
        event=event,
        state="sending",
        attempts=5,
        cycle_attempt=5,
        last_attempt_at=_NOW,
        next_attempt_at=timezone.now() - timedelta(seconds=1),
    )
    assert deliver(send=True)["failed"] == 1
    assert WebhookDelivery.objects.get().last_error == "lease_expired"
    https.assert_not_called()


def test_invalid_event_fails_locally(https: MagicMock) -> None:
    _notify()
    EventNotification.objects.update(payload={"notes": "private"})
    assert deliver(send=True)["failed"] == 1
    assert WebhookDelivery.objects.get().last_error == "invalid_event"
    https.assert_not_called()


@pytest.mark.postgresql
@pytest.mark.django_db(transaction=True)
def test_concurrent_worker_skips_locked_inbox(https: MagicMock) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locking")
    event = _notify()

    def competing_worker() -> int:
        try:
            return deliver(send=True)["skipped"]
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as executor, transaction.atomic():
        EventNotification.objects.select_for_update().get(pk=event.event_id)
        assert executor.submit(competing_worker).result(timeout=10) == 1
    https.assert_not_called()
    assert deliver(send=True)["sent"] == 1


def test_old_attempt_cannot_undo_newer_success(https: MagicMock) -> None:
    event = _notify()

    def late_response(*args: object, **kwargs: object) -> None:
        https.return_value.request.side_effect = None
        WebhookDelivery.objects.filter(pk=event.event_id).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        assert deliver(send=True)["sent"] == 1
        raise TimeoutError

    https.return_value.request.side_effect = late_response
    assert deliver(send=True)["skipped"] == 1
    row = WebhookDelivery.objects.get(pk=event.event_id)
    assert row.state == "sent" and row.attempts == 2 and row.delivered_at is not None
