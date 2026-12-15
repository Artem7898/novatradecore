"""Local synthetic issuer, service quotas and opt-in tenant permissions."""

import json
import secrets
from pathlib import Path
from time import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest
from django.test import AsyncClient, RequestFactory, override_settings

from trades.api.security import authorize_exchange, authorize_ingest, authorize_scoped, current_access, get_access
from trades.models import Trade

_ISSUER = "https://id.example.invalid"
_AUD = "nova-resource"
_POLICY = "NOVA_ACCESS_POLICY"
_PATH = "/api/v1/trades/ingest/"


def _request(token: str, *, secure: bool = True) -> HttpRequest:
    return RequestFactory().get("/", secure=secure, headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def policy() -> dict[str, Any]:
    return {
        "tenants": {"north": {"exchanges": ["binance"], "limit": 20}, "south": {"exchanges": ["other"], "limit": 20}},
        "clients": {
            "test-client": {"tenant": "north", "scopes": ["trades:write"]},
            "second": {"tenant": "north", "scopes": ["trades:read"]},
            "third": {"tenant": "south", "scopes": ["trades:read"]},
        },
    }


@pytest.fixture(scope="module")
def issuer_key() -> rsa.RSAPrivateKey:
    # Generated for this test process only. No private material is written to fixtures.
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _write_public(key: rsa.RSAPrivateKey, path: Path) -> str:
    path.write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    return str(path)


@pytest.fixture
def federation(policy: dict[str, Any], tmp_path: Path, issuer_key: rsa.RSAPrivateKey) -> dict[str, Any]:
    return {
        **policy,
        "issuer": _ISSUER,
        "audience": _AUD,
        "keys": {"one": _write_public(issuer_key, tmp_path / "one.pem")},
        "subjects": {
            "service-a": {"kind": "service", "client_id": "ingestor", "tenant": "north", "scopes": ["trades:write"]},
            "person-a": {"kind": "person", "client_id": "console", "tenant": "south", "scopes": ["trades:read"]},
        },
    }


def _signed(key: rsa.RSAPrivateKey, kid: str = "one", typ: str = "at+jwt", **fields: object) -> str:
    now = int(time())
    claims: dict[str, object] = {
        "iss": _ISSUER,
        "aud": _AUD,
        "sub": "service-a",
        "client_id": "ingestor",
        "iat": now,
        "exp": now + 120,
        "tenant": "north",
        "scope": "trades:read trades:write",
        **fields,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid, "typ": typ})


async def test_no_implicit_read_access(monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]) -> None:
    monkeypatch.delenv(_POLICY, raising=False)
    request = RequestFactory().get("/", headers=auth_headers, secure=True)
    assert await authorize_ingest(request) is None
    assert current_access(request) is None and authorize_exchange(request, "any") is None
    with pytest.raises(PermissionDenied):
        get_access(request)
    denied = await authorize_scoped(request)
    assert denied is not None and denied.status_code == 401


@pytest.mark.django_db(transaction=True)
async def test_v1_enforces_exchange_after_payload_validation(
    monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any], trade_payload: dict[str, str], auth_headers: dict[str, str]
) -> None:
    monkeypatch.setenv(_POLICY, json.dumps(policy))
    client = AsyncClient()

    async def post(data: dict[str, str]) -> int:
        return (
            await client.post(_PATH, data, content_type="application/json", headers=auth_headers, secure=True)
        ).status_code

    assert await post({**trade_payload, "exchange_id": " "}) == 422
    assert await post({**trade_payload, "exchange_id": "other"}) == 403
    assert await Trade.objects.acount() == 0
    assert await post(trade_payload) == 201
    assert await post(trade_payload) == 200
    assert await Trade.objects.acount() == 1


async def test_shared_tenant_quota_and_independent_tenants(
    monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any]
) -> None:
    keys = {name: secrets.token_urlsafe(32) for name in ["test-client", "second", "third", "unassigned"]}
    policy["tenants"]["north"]["limit"] = 1
    monkeypatch.setenv(_POLICY, json.dumps(policy))
    monkeypatch.setattr("trades.api.security.time", lambda: 121.0)
    with override_settings(INGEST_API_TOKENS=keys):
        for name, expected in [("test-client", 403), ("unassigned", 401)]:
            denied = await authorize_scoped(_request(keys[name]))
            assert denied is not None and denied.status_code == expected
        insecure = await authorize_ingest(_request(keys["test-client"], secure=False))
        assert insecure is not None and insecure.status_code == 403
        assert await authorize_ingest(_request(keys["test-client"])) is None
        second = _request(keys["second"])
        limited = await authorize_scoped(second)
        assert limited is not None and limited.status_code == 429 and limited["Retry-After"] == "59"
        assert current_access(second) is None
        third = _request(keys["third"])
        assert await authorize_scoped(third) is None
        assert get_access(third).exchanges == {"other"} and get_access(third).kind == "api_key"


async def test_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any]) -> None:
    policy["tenants"]["south"]["exchanges"] = ["binance"]
    for raw in ("", "[]", '{"tenants":{}, "tenants":{}}', json.dumps(policy)):
        monkeypatch.setenv(_POLICY, raw)
        denied = await authorize_ingest(_request(secrets.token_urlsafe(32)))
        assert denied is not None and denied.status_code == 503


async def test_scopes_intersect_with_grants(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any], issuer_key: rsa.RSAPrivateKey
) -> None:
    monkeypatch.setenv(_POLICY, json.dumps(federation))
    service = _request(_signed(issuer_key))
    assert await authorize_ingest(service) is None
    access = get_access(service)
    assert access.tenant == "north" and access.kind == "service" and access.scopes == {"trades:write"}
    assert len(access.subject) == 64
    denied = await authorize_scoped(service)
    assert denied is not None and denied.status_code == 403 and current_access(service) is None
    person = _request(_signed(issuer_key, sub="person-a", tenant="south", client_id="console"))
    assert await authorize_scoped(person) is None
    assert get_access(person).kind == "person" and get_access(person).exchanges == {"other"}
    denied = await authorize_ingest(person)
    assert denied is not None and denied.status_code == 403
    denied = await authorize_ingest(_request(_signed(issuer_key, scope="trades:read")))
    assert denied is not None and denied.status_code == 403


async def test_pinned_access_token_claims(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any], issuer_key: rsa.RSAPrivateKey
) -> None:
    monkeypatch.setenv(_POLICY, json.dumps(federation))
    for token in [
        _signed(issuer_key, iss="https://different.example.invalid"),
        _signed(issuer_key, aud="some-other-api"),
        _signed(issuer_key, sub="unknown"),
        _signed(issuer_key, tenant="south"),
        _signed(issuer_key, client_id="console"),
        _signed(issuer_key, scope=None),
        _signed(issuer_key, exp=1),
        _signed(issuer_key, exp=int(time()) + 7200),
        _signed(issuer_key, exp=None),
        _signed(issuer_key, typ="JWT"),
        _signed(issuer_key, kid="unknown"),
    ]:
        denied = await authorize_ingest(_request(token))
        assert denied is not None and denied.status_code == 401 and token.encode() not in denied.content


async def test_key_rotation_and_local_configuration(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any], issuer_key: rsa.RSAPrivateKey, tmp_path: Path
) -> None:
    next_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    federation["keys"]["two"] = _write_public(next_key, tmp_path / "two.pem")
    monkeypatch.setenv(_POLICY, json.dumps(federation))
    assert await authorize_ingest(_request(_signed(issuer_key))) is None
    assert await authorize_ingest(_request(_signed(next_key, kid="two"))) is None
    wrong = await authorize_ingest(_request(_signed(issuer_key, kid="two")))
    assert wrong is not None and wrong.status_code == 401
    del federation["keys"]["one"]
    monkeypatch.setenv(_POLICY, json.dumps(federation))
    revoked = await authorize_ingest(_request(_signed(issuer_key)))
    assert revoked is not None and revoked.status_code == 401
    for override in [
        {"issuer": "http://id.example.invalid"},
        {"keys": {"two": "relative.pem"}},
        {"keys": {"two": str(tmp_path / "missing.pem")}},
        {"clients": {"x": {"tenant": "unmapped", "scopes": ["trades:read"]}}},
    ]:
        monkeypatch.setenv(_POLICY, json.dumps({**federation, **override}))
        denied = await authorize_ingest(_request(_signed(next_key, kid="two")))
        assert denied is not None and denied.status_code == 503
