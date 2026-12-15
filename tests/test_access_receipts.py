"""Receipts keep only the identifiers needed to explain REST decisions."""

import json
from unittest.mock import patch

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import AsyncClient, Client

from trades.models import AccessRecord, Trade

pytestmark = pytest.mark.django_db(transaction=True)
URL = "/api/v1/trades/ingest/"


@pytest.fixture
def audit(settings, monkeypatch):
    settings.MIDDLEWARE = [*settings.MIDDLEWARE[:2], "trades.access_audit.ActionMiddleware", *settings.MIDDLEWARE[2:]]
    monkeypatch.setenv(
        "NOVA_ACCESS_POLICY",
        json.dumps(
            {
                "tenants": {"sandbox": {"exchanges": ["demo"], "limit": 100}},
                "clients": {"test-client": {"tenant": "sandbox", "scopes": ["trades:read", "trades:write"]}},
            }
        ),
    )


async def test_receipt_scope_and_correlation(audit, auth_headers, trade_payload):
    client = AsyncClient()
    response = await client.post(
        URL, trade_payload | {"exchange_id": "demo"}, content_type="application/json", headers=auth_headers, secure=True
    )
    assert response.status_code == 201
    item = await AccessRecord.objects.aget()
    assert item.action == "v1.ingest" and item.status == 201
    assert response.headers["X-Correlation-ID"] == item.correlation_id
    assert len(item.actor) == len(item.tenant) == 64
    assert "sandbox" not in str(vars(item))
    assert (await client.get("/api/v2/trades/", secure=True, headers=auth_headers)).status_code == 200
    second = await AccessRecord.objects.aget(action="v2.list")
    assert second.actor == item.actor and second.tenant == item.tenant


def test_denied_and_ignored(audit):
    client = Client()
    assert client.get("/health/live/").status_code == 200
    assert client.post(URL, secure=True).status_code == 401
    record = AccessRecord.objects.get()
    assert record.actor == record.tenant == "" and record.status == 401
    if connection.vendor == "postgresql":
        with pytest.raises(IntegrityError), transaction.atomic():
            AccessRecord.objects.all().update(status=200)
        with pytest.raises(IntegrityError), transaction.atomic():
            AccessRecord.objects.all().delete()
        assert AccessRecord.objects.get().status == 401


def test_receipt_unavailable_retry_same_key(audit, auth_headers, trade_payload):
    client = Client()

    def post():
        return client.post(
            URL,
            trade_payload | {"exchange_id": "demo"},
            content_type="application/json",
            headers=auth_headers,
            secure=True,
        )

    with patch.object(AccessRecord.objects, "create", side_effect=DatabaseError):
        assert post().status_code == 503
    assert post().status_code == 200
    assert Trade.objects.count() == 1
    assert AccessRecord.objects.get().status == 200
