"""Deployment settings must reject missing credentials and unsafe defaults."""

import json
import runpy

import pytest
from django.core.exceptions import ImproperlyConfigured

from config.settings.base import parse_ingest_tokens


@pytest.fixture
def production_environment(monkeypatch):
    values = {
        "SECRET_KEY": "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-generated-secret",
        "ALLOWED_HOSTS": "trades.example.org",
        "INGEST_API_TOKENS": json.dumps({"ingestor": "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"}),
        "DATABASE_PASSWORD": "generated-database-credential-for-settings-tests",
        "REDIS_URL": "redis://redis.internal:6379/1",
        "TRUST_PROXY_HEADERS": "false",
        "SECURE_SSL_REDIRECT": "true",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


@pytest.mark.parametrize(
    "missing", ["SECRET_KEY", "ALLOWED_HOSTS", "INGEST_API_TOKENS", "DATABASE_PASSWORD", "REDIS_URL"]
)
def test_production_requires_explicit_credentials_and_hosts(production_environment, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(ImproperlyConfigured, match=missing):
        runpy.run_module("config.settings.production")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SECRET_KEY", "short"),
        ("SECRET_KEY", "django-insecure-" + "aB0123456789" * 6),
        ("ALLOWED_HOSTS", "*"),
        ("ALLOWED_HOSTS", "https://trades.example.org"),
        ("INGEST_API_TOKENS", "{}"),
        ("INGEST_API_TOKENS", json.dumps({"client": "short"})),
        ("INGEST_API_TOKENS", json.dumps({"client": "test-token-not-valid-in-production-0123456789"})),
        ("DATABASE_PASSWORD", "nova_pass"),
        ("DATABASE_PASSWORD", "a-short-nondefault-password"),
        ("REDIS_URL", "https://redis.internal"),
        ("SECURE_SSL_REDIRECT", "typo"),
        ("TRUST_PROXY_HEADERS", "typo"),
    ],
)
def test_production_rejects_unsafe_configuration(production_environment, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ImproperlyConfigured, match=name):
        runpy.run_module("config.settings.production")


def test_production_enables_security_and_shared_rate_limiting(production_environment):
    configured = runpy.run_module("config.settings.production")
    assert configured["DEBUG"] is False
    assert configured["DATABASES"]["default"]["CONN_MAX_AGE"] == 0
    assert configured["CACHES"]["default"]["BACKEND"] == "django.core.cache.backends.redis.RedisCache"
    assert configured["SESSION_COOKIE_SECURE"] is True
    assert configured["CSRF_COOKIE_SECURE"] is True
    assert configured["SECURE_SSL_REDIRECT"] is True
    assert "SECURE_PROXY_SSL_HEADER" not in configured
    assert "django.middleware.clickjacking.XFrameOptionsMiddleware" in configured["MIDDLEWARE"]


def test_production_transport_defaults(production_environment, monkeypatch):
    for name in ("SECURE_SSL_REDIRECT", "TRUST_PROXY_HEADERS", "SECURE_HSTS_SECONDS", "CSRF_TRUSTED_ORIGINS"):
        monkeypatch.delenv(name, raising=False)
    configured = runpy.run_module("config.settings.production")
    assert configured["MIDDLEWARE"][0] == "django.middleware.security.SecurityMiddleware"
    assert "django.middleware.csrf.CsrfViewMiddleware" in configured["MIDDLEWARE"]
    assert configured["SECURE_SSL_REDIRECT"] is True
    assert configured["SECURE_REDIRECT_EXEMPT"] == [r"^health/live/$", r"^health/ready/$"]
    assert configured["SECURE_HSTS_SECONDS"] == 3600
    assert "SECURE_PROXY_SSL_HEADER" not in configured
    assert configured["CSRF_TRUSTED_ORIGINS"] == []
    assert configured["SECURE_CONTENT_TYPE_NOSNIFF"] is True
    assert configured["SECURE_REFERRER_POLICY"] == "same-origin"
    assert configured["X_FRAME_OPTIONS"] == "DENY"


@pytest.mark.parametrize("seconds", ["0", "-1", "31536001", "invalid"])
def test_production_requires_bounded_hsts_lifetime(production_environment, monkeypatch, seconds):
    monkeypatch.setenv("SECURE_HSTS_SECONDS", seconds)
    with pytest.raises(ImproperlyConfigured, match="SECURE_HSTS_SECONDS"):
        runpy.run_module("config.settings.production")


def test_forwarded_scheme_is_trusted_only_with_explicit_opt_in(production_environment, monkeypatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    configured = runpy.run_module("config.settings.production")
    assert configured["SECURE_PROXY_SSL_HEADER"] == ("HTTP_X_FORWARDED_PROTO", "https")


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "null",
        "not-json",
        '{"client":123}',
        '{"": "credential"}',
        '{"client": "has whitespace"}',
        '{"one": "same", "two": "same"}',
    ],
)
def test_token_configuration_rejects_ambiguous_or_malformed_values(value):
    with pytest.raises(ImproperlyConfigured, match="INGEST_API_TOKENS"):
        parse_ingest_tokens(value)


def test_pool_is_explicit_and_bounded(production_environment, monkeypatch):
    monkeypatch.delenv("DATABASE_POOL_ENABLED", raising=False)
    assert "pool" not in runpy.run_module("config.settings.production")["DATABASES"]["default"]["OPTIONS"]
    monkeypatch.setenv("DATABASE_POOL_ENABLED", "true")
    monkeypatch.setenv("DATABASE_POOL_MAX", "4")
    monkeypatch.setenv("DATABASE_POOL_TIMEOUT", "2")
    monkeypatch.setenv("DATABASE_POOL_WAITING", "8")
    options = runpy.run_module("config.settings.production")["DATABASES"]["default"]["OPTIONS"]
    assert options["pool"] == {"min_size": 1, "max_size": 4, "timeout": 2, "max_waiting": 8}
    monkeypatch.setenv("DATABASE_POOL_MAX", "65")
    with pytest.raises(ImproperlyConfigured):
        runpy.run_module("config.settings.production")


def test_secrets_from_external_mounts(production_environment, monkeypatch, tmp_path):
    for name in ("SECRET_KEY", "DATABASE_PASSWORD", "INGEST_API_TOKENS", "REDIS_URL"):
        target = tmp_path / name
        target.write_text(production_environment[name] + "\n")
        monkeypatch.setenv(f"{name}_FILE", str(target))
        monkeypatch.delenv(name)
    config = runpy.run_module("config.settings.production")
    assert config["SECRET_KEY"] == production_environment["SECRET_KEY"]
    assert config["INGEST_API_TOKENS"] == json.loads(production_environment["INGEST_API_TOKENS"])
    assert config["REDIS_URL"] == production_environment["REDIS_URL"]
    assert config["DATABASES"]["default"]["PASSWORD"] == production_environment["DATABASE_PASSWORD"]
    monkeypatch.setenv("SECRET_KEY", production_environment["SECRET_KEY"])
    with pytest.raises(ImproperlyConfigured, match="SECRET_KEY_FILE"):
        runpy.run_module("config.settings.production")
    monkeypatch.delenv("SECRET_KEY")
    monkeypatch.setenv("SECRET_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(ImproperlyConfigured, match="SECRET_KEY_FILE"):
        runpy.run_module("config.settings.production")


def test_tls_policy(production_environment, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_POOL_ENABLED", "true")
    monkeypatch.setenv("NOVA_REQUIRE_TLS", "true")
    monkeypatch.setenv("DATABASE_SSLROOTCERT", str(tmp_path / "ca.pem"))
    (tmp_path / "ca.pem").touch()
    with pytest.raises(ImproperlyConfigured, match="NOVA_REQUIRE_TLS"):
        runpy.run_module("config.settings.production")
    monkeypatch.setenv("REDIS_URL", "rediss://redis.internal:6379/1")
    config = runpy.run_module("config.settings.production")
    options = config["DATABASES"]["default"]["OPTIONS"]
    assert options["sslmode"] == "verify-full" and options["pool"]["max_size"] == 8
    assert config["CACHES"]["default"]["OPTIONS"]["ssl_check_hostname"] is True
