"""One Redis round trip per admission counter, shared by the worker's threads."""

from threading import Lock
from typing import Protocol, cast

from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache
from django.core.signals import setting_changed
from django.dispatch import receiver

# Match RedisCache.add(..., timeout) and RedisCache.incr() in one atomic operation.
# A counter always starts with its TTL. Further requests leave that TTL unchanged.
_INCREMENT = """
if redis.call('SET', KEYS[1], 1, 'EX', ARGV[1], 'NX') then
    return 1
end
return redis.call('INCR', KEYS[1])
"""


class _Client(Protocol):
    def execute_command(self, *args: object) -> object: ...


_lock = Lock()
_shared: tuple[RedisCache, _Client] | None = None


@receiver(setting_changed)
def _reset(*, setting: str, **kwargs: object) -> None:
    """Discard the client when Django swaps cache settings."""
    global _shared
    if setting == "CACHES":
        with _lock:
            _shared = None


def _counter() -> tuple[RedisCache, _Client]:
    global _shared
    with _lock:
        if _shared is None:
            backend = caches["default"]
            if type(backend) is not RedisCache:
                raise RuntimeError("redis_cache_required")
            # Django 5.2 keeps pools local to a cache instance. Pin its writer once
            # so asyncio.to_thread calls share the configured TLS and timeout options.
            client = backend._cache.get_client(write=True)
            _shared = backend, cast(_Client, client)
        return _shared


def increment(cache_key: str, timeout: int) -> int:
    """Let the caller return 503 on any Redis or response error. Never retry locally."""
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("invalid_counter_timeout")
    backend, client = _counter()
    key = backend.make_and_validate_key(cache_key)
    count = client.execute_command("EVAL", _INCREMENT, 1, key, timeout)
    if type(count) is not int or count <= 0:
        raise ValueError("invalid_counter_response")
    return count
