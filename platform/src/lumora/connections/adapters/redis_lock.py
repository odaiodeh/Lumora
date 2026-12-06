"""Redis distributed single-flight mutex with compare-and-delete lease safety (S-04)."""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis

from lumora.connections.errors import ConnectionRefreshLockTimeoutError

_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class RedisSingleFlightLock:
    """Distributed per-connection lock using Redis SET NX PX + compare-and-delete Lua release."""

    def __init__(
        self,
        redis: Redis,
        *,
        poll_interval_seconds: float = 0.02,
    ) -> None:
        self._redis = redis
        self._poll = poll_interval_seconds

    @asynccontextmanager
    async def acquire(
        self,
        key: str,
        *,
        lease_seconds: float,
        wait_timeout_seconds: float,
    ) -> AsyncIterator[None]:
        token = secrets.token_urlsafe(24)
        lease_ms = max(1, int(lease_seconds * 1000))
        deadline = time.monotonic() + wait_timeout_seconds

        while True:
            acquired = await self._redis.set(key, token, nx=True, px=lease_ms)
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise ConnectionRefreshLockTimeoutError(
                    f"Timed out waiting for Redis single-flight refresh lock {key!r}"
                )
            await asyncio.sleep(self._poll)

        try:
            yield
        finally:
            await self._redis.eval(_RELEASE_LUA, 1, key, token)
