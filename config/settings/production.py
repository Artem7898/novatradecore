"""Fail-closed production settings for a deployment behind a trusted TLS ingress."""

# pyright: reportConstantRedefinition=false

import os
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from . import base
from .base import *  # noqa: F403


def _required(name: str) -> str:
    value = os.getenv(name, "")
    if name in {"SECRET_KEY", "REDIS_URL", "INGEST_API_TOKENS", "DATABASE_PASSWORD"}:
        source = os.getenv(f"{name}_FILE")
        if source is not None:
            if value or not Path(source).is_absolute():
                raise ImproperlyConfigured(f"Choose only {name} or an absolute {name}_FILE")
            try:
                value = Path(source).read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, ValueError):
                raise ImproperlyConfigured(f"Cannot read {name}_FILE") from None
    if not value.strip():
        raise ImproperlyConfigured(f"{name} is required in production")
    return value


def _is_placeholder(value: str) -> bool:
    return value.lower().startswith(("django-insecure-", "replace-", "change-me", "test-token", "development-"))


DEBUG = False
SECRET_KEY = _required("SECRET_KEY")
if len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 10 or _is_placeholder(SECRET_KEY):
    raise ImproperlyConfigured("SECRET_KEY must be a unique generated production secret of at least 50 characters")
ALLOWED_HOSTS = [host.strip() for host in _required("ALLOWED_HOSTS").split(",") if host.strip()]
if not ALLOWED_HOSTS or any("*" in host or "://" in host or "/" in host for host in ALLOWED_HOSTS):
    raise ImproperlyConfigured("ALLOWED_HOSTS must contain explicit hosts without wildcards or URL schemes")
INGEST_API_TOKENS = base.parse_ingest_tokens(_required("INGEST_API_TOKENS"))
if not INGEST_API_TOKENS or any(len(token) < 32 or _is_placeholder(token) for token in INGEST_API_TOKENS.values()):
    raise ImproperlyConfigured("INGEST_API_TOKENS requires generated production credentials of at least 32 characters")
_database_password = _required("DATABASE_PASSWORD")
if len(_database_password) < 32 or _is_placeholder(_database_password):
    raise ImproperlyConfigured("DATABASE_PASSWORD must be a generated production credential of at least 32 characters")
DATABASES = {"default": {**base.DATABASES["default"], "PASSWORD": _database_password}}
REDIS_URL = _required("REDIS_URL")
NOVA_OUTBOX_REDIS_URL = os.getenv("NOVA_OUTBOX_REDIS_URL") or REDIS_URL
try:
    _redis_location = urlsplit(REDIS_URL)
except ValueError as exc:
    raise ImproperlyConfigured("REDIS_URL must be a redis:// or rediss:// URL") from exc
if _redis_location.scheme not in {"redis", "rediss"} or not _redis_location.hostname:
    raise ImproperlyConfigured("REDIS_URL must be a redis:// or rediss:// URL")
CACHES: dict[str, dict[str, Any]] = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": "novatradecore",
        "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
    }
}
SECURE_SSL_REDIRECT = base.env_bool("SECURE_SSL_REDIRECT", True)
# The liveness endpoint carries no user data and is used by the container's HTTP probe.
SECURE_REDIRECT_EXEMPT = [r"^health/live/$", r"^health/ready/$"]
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = base.env_int("SECURE_HSTS_SECONDS", 3600, maximum=31_536_000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()]
# Enable only when the deployment restricts access to an ingress that overwrites this header.
if base.env_bool("TRUST_PROXY_HEADERS", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Per-worker, opt-in. Leave connection budget for release commands and monitoring.
if base.env_bool("DATABASE_POOL_ENABLED", False):
    DATABASES["default"]["OPTIONS"] = {
        "connect_timeout": 10,
        "pool": {
            "min_size": 1,
            "max_size": base.env_int("DATABASE_POOL_MAX", 8, maximum=64),
            "timeout": base.env_int("DATABASE_POOL_TIMEOUT", 2, maximum=30),
            "max_waiting": base.env_int("DATABASE_POOL_WAITING", 32, maximum=1024),
        },
    }

if base.env_bool("NOVA_REQUIRE_TLS", False):
    _root_ca = _required("DATABASE_SSLROOTCERT")
    if (
        not Path(_root_ca).is_file()
        or _redis_location.scheme != "rediss"
        or _redis_location.query
        or not SECURE_SSL_REDIRECT
    ):
        raise ImproperlyConfigured("NOVA_REQUIRE_TLS needs a PostgreSQL CA, rediss without query options and HTTPS")
    if base.NOVA_OUTBOX_ENABLED:
        _broker = urlsplit(NOVA_OUTBOX_REDIS_URL)
        if _broker.scheme != "rediss" or not _broker.hostname or _broker.query:
            raise ImproperlyConfigured("NOVA_REQUIRE_TLS needs rediss without query options for the broker")
    _options = cast(dict[str, Any], DATABASES["default"]["OPTIONS"])
    _options.update(sslmode="verify-full", sslrootcert=_root_ca)
    CACHES["default"]["OPTIONS"].update(ssl_cert_reqs="required", ssl_check_hostname=True)
