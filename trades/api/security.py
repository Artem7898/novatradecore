"""Service authentication and shared fixed-window admission control for ingestion."""

import hashlib
import os
import secrets
from asyncio import to_thread
from collections.abc import Mapping
from time import time
from typing import cast

import structlog
from django.conf import settings
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, JsonResponse

from trades.api.identity import Access, InvalidPolicy, load_policy, resolve
from trades.services.admission import increment

logger = structlog.get_logger(__name__)
_ACCESS_ATTR = "_nova_access"


def _unauthorized() -> JsonResponse:
    response = JsonResponse({"error": "Unauthorized"}, status=401)
    response["WWW-Authenticate"] = "Bearer"
    return response


def _increment_counter(cache_key: str, timeout: int) -> int:
    """Use backend atomic operations; BaseCache.aincr() is a non-atomic get/set."""
    if settings.NOVA_REDIS_COUNTER and type(caches["default"]) is RedisCache:
        return increment(cache_key, timeout)
    if cache.add(cache_key, 1, timeout=timeout):
        return 1
    return cache.incr(cache_key)


def current_access(request: HttpRequest) -> Access | None:
    access = getattr(request, _ACCESS_ATTR, None)
    return access if isinstance(access, Access) else None


def get_access(request: HttpRequest) -> Access:
    access = current_access(request)
    if access is None:
        raise PermissionDenied
    return access


def _forbidden() -> JsonResponse:
    return JsonResponse({"error": "Forbidden"}, status=403)


def _unavailable() -> JsonResponse:
    response = JsonResponse({"error": "Admission control unavailable"}, status=503)
    response["Retry-After"] = "1"
    return response


def authorize_exchange(request: HttpRequest, exchange_id: str) -> JsonResponse | None:
    """Run after v1 validation and before looking up an event key."""
    access = current_access(request)
    if access is not None:
        return None if exchange_id in access.exchanges else _forbidden()
    return _forbidden() if "NOVA_ACCESS_POLICY" in os.environ else None


async def authorize_ingest(request: HttpRequest) -> JsonResponse | None:
    return await to_thread(authorize_ingest_sync, request)


def authorize_ingest_sync(request: HttpRequest) -> JsonResponse | None:
    return _authorize(request, "trades:write", legacy=True)


async def authorize_scoped(request: HttpRequest, scope: str = "trades:read") -> JsonResponse | None:
    """No legacy fallback for external read access."""
    return await to_thread(_authorize, request, scope, legacy=False)


def _authorize(request: HttpRequest, scope: str, *, legacy: bool) -> JsonResponse | None:
    setattr(request, _ACCESS_ATTR, None)
    raw = os.environ.get("NOVA_ACCESS_POLICY")
    if raw is None and not legacy:
        return _unauthorized()
    if raw is not None and not request.is_secure():
        return _forbidden()
    scheme, separator, credential = request.headers.get("Authorization", "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not credential
        or len(credential) > (8192 if raw is not None else 1024)
    ):
        return _unauthorized()
    principal: str | None = None
    configured_tokens = cast(Mapping[str, str], settings.INGEST_API_TOKENS)
    for client_name, expected in configured_tokens.items():
        if secrets.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
            principal = client_name
    limit = cast(int, settings.INGEST_RATE_LIMIT)
    if raw is None:
        return _unauthorized() if principal is None else _admit(principal, limit)
    try:
        access = resolve(load_policy(raw), principal, credential)
    except InvalidPolicy:
        return _unavailable()
    if access is None:
        return _unauthorized()
    if scope not in access.scopes:
        return _forbidden()
    denied = _admit("scoped:" + access.subject, limit)
    if denied is None:
        denied = _admit("tenant:" + access.tenant, access.limit)
    if denied is None:
        setattr(request, _ACCESS_ATTR, access)
    return denied


def _admit(principal: str, limit: int) -> JsonResponse | None:
    window_seconds = cast(int, settings.INGEST_RATE_WINDOW_SECONDS)
    timestamp = int(time())
    window = timestamp // window_seconds
    retry_after = max(1, window_seconds - timestamp % window_seconds)
    principal_hash = hashlib.sha256(principal.encode("utf-8")).hexdigest()
    cache_key = f"ingest-rate:{principal_hash}:{window}"
    try:
        count = _increment_counter(cache_key, window_seconds + 1)
    except Exception as exc:
        # Exception messages can include Redis credentials; retain only the failure category.
        logger.error("ingest_rate_limit_unavailable", error_type=type(exc).__name__)
        return _unavailable()
    if count > limit:
        response = JsonResponse({"error": "Rate limit exceeded"}, status=429)
        response["Retry-After"] = str(retry_after)
        return response
    return None
