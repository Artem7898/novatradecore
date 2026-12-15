"""The Redis fast path must share counters and expiry with Django RedisCache."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.core.cache.backends.redis import RedisCacheClient
from django.test import RequestFactory, override_settings
from redis.exceptions import RedisError

from trades.api.security import authorize_ingest
from trades.services.admission import increment


def _config(url: str = "redis://unused.invalid/0") -> dict[str, dict[str, object]]:
    return {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": url,
            "KEY_PREFIX": f"test-admission-{uuid4().hex}",
            "VERSION": 17,
            "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
        }
    }


def test_counter_shares_writer_and_tracks_django_cache_configuration() -> None:
    client = Mock()
    client.execute_command.return_value = 1
    with patch.object(RedisCacheClient, "get_client", return_value=client) as writer:
        with override_settings(CACHES=_config()):
            key = cache.make_key("window")
            with ThreadPoolExecutor(max_workers=4) as pool:
                assert list(pool.map(increment, ["window"] * 4, [61] * 4)) == [1] * 4
            writer.assert_called_once_with(write=True)
            assert client.execute_command.call_count == 4
            assert client.execute_command.call_args.args[0] == "EVAL"
            assert client.execute_command.call_args.args[2:] == (1, key, 61)
        with override_settings(CACHES=_config()):
            assert key != cache.make_key("window")
            assert increment("window", 2) == 1
            assert writer.call_count == 2
            assert client.execute_command.call_args.args[2:] == (1, cache.make_key("window"), 2)


@pytest.mark.parametrize("invalid", [None, False, True, 0, -1, "1", 1.5])
def test_invalid_counter_never_admits(invalid: object) -> None:
    client = Mock()
    client.execute_command.return_value = invalid
    with override_settings(CACHES=_config()), patch.object(RedisCacheClient, "get_client", return_value=client):
        with pytest.raises(ValueError, match="invalid_counter_response"):
            increment("window", 61)
        client.execute_command.assert_called_once()


def test_wrong_backend_or_timeout_cannot_issue_a_command() -> None:
    with pytest.raises(ValueError, match="invalid_counter_timeout"):
        increment("window", 0)
    with pytest.raises(RuntimeError, match="redis_cache_required"):
        increment("window", 61)


async def test_counter_failure_returns_503_without_a_second_attempt(auth_headers: dict[str, str]) -> None:
    request = RequestFactory().post("/api/v1/trades/ingest/", headers=auth_headers)
    client = Mock()
    client.execute_command.side_effect = RedisError("unavailable")
    with (
        override_settings(CACHES=_config(), NOVA_REDIS_COUNTER=True),
        patch.object(RedisCacheClient, "get_client", return_value=client),
    ):
        response = await authorize_ingest(request)
        assert response is not None and response.status_code == 503
        assert response["Retry-After"] == "1"
        client.execute_command.assert_called_once()


@pytest.mark.integration
def test_atomic_redis_counter_uses_one_expiring_key_across_threads_and_django() -> None:
    url = os.getenv("TEST_REDIS_URL")
    if not url and os.getenv("TEST_DATABASE_ENGINE") == "postgresql":
        url = os.getenv("REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise a real Redis counter")

    key = f"window:{uuid4().hex}"
    barrier = Barrier(8, timeout=10)

    def count(_: int) -> int:
        barrier.wait()
        return increment(key, 60)

    with override_settings(CACHES=_config(url)):
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                assert sorted(pool.map(count, range(32))) == list(range(1, 33))
            assert cache.get(key) == 32
            assert cache.incr(key) == 33
            assert increment(key, 600) == 34
            client = RedisCacheClient([url], socket_connect_timeout=2, socket_timeout=2).get_client(write=True)
            ttl = client.ttl(cache.make_key(key))
            assert isinstance(ttl, int) and 0 < ttl <= 60
        finally:
            cache.delete(key)
