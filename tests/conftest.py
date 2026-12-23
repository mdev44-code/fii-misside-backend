"""Fixtures partagées — pour l'instant un FakeRedis en mémoire.

On ne touche pas à Redis au vrai : chaque test qui a besoin du cache
installe ce fake comme ``_redis_client`` dans le module
``app.infrastructure.cache.redis``, le temps du test.
"""

from __future__ import annotations

import pytest

from app.infrastructure.cache import redis as redis_module


class FakeRedis:
    """Mock minimal de redis.asyncio.Redis.

    Supporte seulement les opérations utilisées par les helpers du
    projet (``setex``, ``get``, ``delete``, ``exists``, ``incr``,
    ``expire``, ``ttl``). Les TTL sont mémorisés mais n'expirent pas
    tout seuls : ce fake ne simule pas le temps. Un test qui aurait
    besoin de simuler l'expiration doit appeler ``expire_now(key)``.
    """

    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self._ttls: dict[str, int] = {}

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self._store[key] = str(value)
        self._ttls[key] = int(ttl)

    async def get(self, key: str) -> str | None:
        return self._store.get(key)

    async def delete(self, key: str) -> int:
        existed = key in self._store
        self._store.pop(key, None)
        self._ttls.pop(key, None)
        return 1 if existed else 0

    async def exists(self, key: str) -> int:
        return 1 if key in self._store else 0

    async def incr(self, key: str) -> int:
        current = int(self._store.get(key, "0")) + 1
        self._store[key] = str(current)
        return current

    async def expire(self, key: str, ttl: int) -> bool:
        if key not in self._store:
            return False
        self._ttls[key] = int(ttl)
        return True

    async def ttl(self, key: str) -> int:
        if key not in self._store:
            return -2
        return self._ttls.get(key, -1)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass

    # Helper réservé aux tests qui voudraient forcer une expiration.
    def expire_now(self, key: str) -> None:
        self._store.pop(key, None)
        self._ttls.pop(key, None)


@pytest.fixture
def fake_redis(monkeypatch):
    """Installe un FakeRedis frais pour la durée du test."""
    fake = FakeRedis()
    monkeypatch.setattr(redis_module, "_redis_client", fake)
    return fake
