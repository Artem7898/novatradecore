"""Locally pinned OAuth access-token validation and exchange-bound authorizations."""

import hashlib
import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from pydantic import BaseModel, ConfigDict, Field

_Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\s]+$")]
_Exchange = Annotated[str, Field(min_length=1, max_length=50, pattern=r"^[^\s]+$")]
_Scope = Literal["trades:read", "trades:write"]


class InvalidPolicy(Exception):
    """Configuration failure. Never include validation details or file contents in responses."""


@dataclass(frozen=True)
class Access:
    tenant: str
    subject: str
    kind: str
    exchanges: frozenset[str]
    scopes: frozenset[str]
    limit: int


class _Config(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Tenant(_Config):
    exchanges: list[_Exchange] = Field(min_length=1)
    limit: int = Field(ge=1, le=1_000_000)


class _Grant(_Config):
    tenant: _Name
    scopes: list[_Scope] = Field(min_length=1)


class _Subject(_Grant):
    kind: Literal["service", "person"]
    client_id: _Name


class Policy(_Config):
    tenants: dict[_Name, _Tenant] = Field(min_length=1)
    clients: dict[_Name, _Grant] = Field(default_factory=dict)
    subjects: dict[_Name, _Subject] = Field(default_factory=dict)
    issuer: _Name | None = None
    audience: _Name | None = None
    keys: dict[_Name, str] = Field(default_factory=dict)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidPolicy
    return result


@lru_cache(maxsize=1)
def load_policy(raw: str) -> Policy:
    """Only settings supplied by the operator can name keys, issuers or exchanges."""
    try:
        policy = Policy.model_validate(json.loads(raw, object_pairs_hook=_unique))
        assigned: set[str] = set()
        for tenant in policy.tenants.values():
            for exchange in tenant.exchanges:
                if exchange in assigned:
                    raise InvalidPolicy
                assigned.add(exchange)
        if any(g.tenant not in policy.tenants for g in (*policy.clients.values(), *policy.subjects.values())):
            raise InvalidPolicy
        if policy.subjects or policy.issuer or policy.audience or policy.keys:
            if not (policy.issuer and policy.audience and policy.keys):
                raise InvalidPolicy
            url = urlsplit(policy.issuer)
            if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
                raise InvalidPolicy
            if any(not os.path.isabs(name) for name in policy.keys.values()):
                raise InvalidPolicy
        return policy
    except (ValueError, RecursionError):
        raise InvalidPolicy from None


def _public_key(filename: str) -> RSAPublicKey:
    try:
        with Path(filename).open("rb") as stream:
            pem = stream.read(16_385)
        if len(pem) > 16_384 or not pem.startswith(b"-----BEGIN PUBLIC KEY-----"):
            raise InvalidPolicy
        key = load_pem_public_key(pem)
        if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
            raise InvalidPolicy
        return key
    except (OSError, ValueError, UnsupportedAlgorithm):
        raise InvalidPolicy from None


def _access(policy: Policy, grant: _Grant, principal: str, kind: str, scopes: frozenset[str]) -> Access:
    tenant = policy.tenants[grant.tenant]
    subject = hashlib.sha256(f"{kind}:{principal}".encode()).hexdigest()
    return Access(grant.tenant, subject, kind, frozenset(tenant.exchanges), scopes, tenant.limit)


def resolve(policy: Policy, service: str | None, token: str) -> Access | None:
    """Synchronous verification. File I/O and signature checks must run outside the event loop."""
    if service is not None:
        client = policy.clients.get(service)
        return _access(policy, client, service, "api_key", frozenset(client.scopes)) if client else None
    if not policy.subjects or not token.isascii():
        return None
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("typ") != "at+jwt" or header.get("alg") != "RS256" or not isinstance(kid, str):
            return None
        if not (filename := policy.keys.get(kid)) or set(header) - {"typ", "alg", "kid"}:
            return None
        claims = jwt.decode(
            token,
            _public_key(filename),
            algorithms=["RS256"],
            audience=policy.audience,
            issuer=policy.issuer,
            options={
                "strict_aud": True,
                "require": ["exp", "iat", "iss", "aud", "sub", "client_id", "tenant", "scope"],
            },
        )
        subject = claims["sub"]
        scopes = claims["scope"]
        if not isinstance(subject, str) or not isinstance(scopes, str):
            return None
        grant = policy.subjects.get(subject)
        if not grant or grant.tenant != claims["tenant"] or grant.client_id != claims["client_id"]:
            return None
        if (
            any(type(claims[field]) is not int for field in ("iat", "exp"))
            or not 0 < claims["exp"] - claims["iat"] <= 3600
        ):
            return None
        allowed = frozenset(grant.scopes).intersection(scopes.split())
        return _access(policy, grant, subject, grant.kind, allowed)
    except (jwt.PyJWTError, TypeError, ValueError, OverflowError, RecursionError):
        return None
