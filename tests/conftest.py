"""Fixtures partagées — pour l'instant un FakeRedis en mémoire.

On ne touche pas à Redis au vrai : chaque test qui a besoin du cache
installe ce fake comme ``_redis_client`` dans le module
``app.infrastructure.cache.redis``, le temps du test.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.infrastructure.cache import redis as redis_module


@pytest.fixture(autouse=True)
def _noop_ensure_dues(monkeypatch):
    """Désactive ``ensure_dues`` dans les tests qui mockent la session.

    Les tests du projet s'appuient sur un ``_QueueSession`` FIFO : ils
    pré-posent précisément les résultats attendus pour chaque appel SQL.
    ``ensure_dues`` ajoute plusieurs lectures que ces tests n'ont pas de
    raison d'anticiper ; on la court-circuite donc par défaut. Les tests
    dédiés aux échéances (``test_dues.py``) peuvent restaurer la vraie
    implémentation via ``monkeypatch.undo()``.
    """
    stub = AsyncMock(return_value=None)
    for module in (
        "app.domains.contributions.service",
        "app.domains.treasury.service",
        "app.domains.families.service",
        "app.domains.members.service",
    ):
        try:
            monkeypatch.setattr(f"{module}.ensure_dues", stub)
        except AttributeError:
            pass


class FakeRedis:
    """Mock minimal de redis.asyncio.Redis.

    Supporte les opérations utilisées par les helpers du projet :

    - clés simples : ``setex``, ``get``, ``delete``, ``exists``,
      ``incr``, ``expire``, ``ttl`` ;
    - hash : ``hset``, ``hgetall`` ;
    - set : ``sadd``, ``srem``, ``smembers``.

    Les TTL sont mémorisés mais n'expirent pas tout seuls : ce fake ne
    simule pas le temps. Un test qui aurait besoin de simuler
    l'expiration doit appeler ``expire_now(key)``.
    """

    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self._hashes: dict[str, dict[str, str]] = {}
        self._sets: dict[str, set[str]] = {}
        self._ttls: dict[str, int] = {}

    # ─── String ──────────────────────────────────────────────────────────
    async def setex(self, key: str, ttl: int, value: str) -> None:
        self._store[key] = str(value)
        self._ttls[key] = int(ttl)

    async def get(self, key: str) -> str | None:
        return self._store.get(key)

    async def delete(self, key: str) -> int:
        existed = key in self._store or key in self._hashes or key in self._sets
        self._store.pop(key, None)
        self._hashes.pop(key, None)
        self._sets.pop(key, None)
        self._ttls.pop(key, None)
        return 1 if existed else 0

    async def exists(self, key: str) -> int:
        return 1 if (key in self._store or key in self._hashes or key in self._sets) else 0

    async def incr(self, key: str) -> int:
        current = int(self._store.get(key, "0")) + 1
        self._store[key] = str(current)
        return current

    async def expire(self, key: str, ttl: int) -> bool:
        if key not in self._store and key not in self._hashes and key not in self._sets:
            return False
        self._ttls[key] = int(ttl)
        return True

    async def ttl(self, key: str) -> int:
        if key not in self._store and key not in self._hashes and key not in self._sets:
            return -2
        return self._ttls.get(key, -1)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass

    # ─── Hash ────────────────────────────────────────────────────────────
    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        *,
        mapping: dict[str, str] | None = None,
    ) -> int:
        bucket = self._hashes.setdefault(key, {})
        added = 0
        if mapping:
            for k, v in mapping.items():
                if k not in bucket:
                    added += 1
                bucket[k] = str(v)
        if field is not None:
            if field not in bucket:
                added += 1
            bucket[field] = str(value) if value is not None else ""
        return added

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self._hashes.get(key, {}))

    # ─── Set ─────────────────────────────────────────────────────────────
    async def sadd(self, key: str, *members: str) -> int:
        bucket = self._sets.setdefault(key, set())
        before = len(bucket)
        bucket.update(str(m) for m in members)
        return len(bucket) - before

    async def srem(self, key: str, *members: str) -> int:
        bucket = self._sets.get(key)
        if not bucket:
            return 0
        removed = 0
        for m in members:
            if m in bucket:
                bucket.remove(m)
                removed += 1
        if not bucket:
            self._sets.pop(key, None)
        return removed

    async def smembers(self, key: str) -> set[str]:
        return set(self._sets.get(key, set()))

    # Helper réservé aux tests qui voudraient forcer une expiration.
    def expire_now(self, key: str) -> None:
        self._store.pop(key, None)
        self._hashes.pop(key, None)
        self._sets.pop(key, None)
        self._ttls.pop(key, None)


@pytest.fixture
def fake_redis(monkeypatch):
    """Installe un FakeRedis frais pour la durée du test."""
    fake = FakeRedis()
    monkeypatch.setattr(redis_module, "_redis_client", fake)
    return fake
