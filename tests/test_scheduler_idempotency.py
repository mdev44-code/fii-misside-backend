"""
Garde-fou d'idempotence du rappel de cotisation (cf. MIGRATION_RENDER.md).

Deux comportements testés :

1. deux appels le même jour (jour dans la fenêtre 1-15) → le service de
   diffusion n'est appelé qu'une seule fois ; le second est ignoré par le
   garde-fou ;
2. un appel hors de la fenêtre de jours → aucune session DB ouverte, aucune
   diffusion créée.

La session DB, le service de notifications et ``datetime.now`` sont
mockés : le test se concentre sur la logique de contrôle du job.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from app.infrastructure.scheduler import jobs


class _FakeAsyncSession:
    """Session factice : chaque ``execute()`` dépile une valeur préchargée
    et la renvoie via ``.scalar_one_or_none()``."""

    def __init__(self, execute_returns: list) -> None:
        self._queue = list(execute_returns)
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    async def __aenter__(self) -> "_FakeAsyncSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.closed = True
        return False

    async def execute(self, _stmt):
        value = self._queue.pop(0)
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        return result

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _freeze_now(monkeypatch, *, day_utc: int) -> None:
    """Fige ``jobs.datetime.now(...)`` sur un instant du jour choisi (09:00 UTC).

    Africa/Dakar étant UTC+0 toute l'année, le jour UTC correspond au jour
    Dakar — ce qui suffit pour tester la logique de fenêtre et le garde-fou
    sans manipuler des conversions de fuseau.
    """
    frozen = datetime(2026, 12, day_utc, 9, 0, 0, tzinfo=UTC)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen.replace(tzinfo=None)
            return frozen.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", _FrozenDatetime)


async def test_outside_window_no_broadcast(monkeypatch) -> None:
    """Jour 20 (hors [1-15]) → aucune session, aucun broadcast."""

    service_mock = AsyncMock()
    monkeypatch.setattr(
        "app.domains.notifications.service.NotificationService."
        "send_contribution_reminder_broadcast",
        service_mock,
    )

    session_factory = MagicMock()
    monkeypatch.setattr(jobs, "AsyncSessionLocal", session_factory)

    _freeze_now(monkeypatch, day_utc=20)

    await jobs.send_contribution_reminder_broadcast()

    service_mock.assert_not_called()
    session_factory.assert_not_called()


async def test_two_calls_same_day_produce_one_broadcast(monkeypatch) -> None:
    """Deux appels le jour 5 (dans la fenêtre) → une seule diffusion créée."""

    service_mock = AsyncMock()
    monkeypatch.setattr(
        "app.domains.notifications.service.NotificationService."
        "send_contribution_reminder_broadcast",
        service_mock,
    )

    # 1er appel : guard renvoie None (rien encore) + AssociationSettings None
    # 2e appel : guard renvoie un UUID (une diffusion existe déjà) → skip
    first_session = _FakeAsyncSession(execute_returns=[None, None])
    second_session = _FakeAsyncSession(execute_returns=[uuid4()])
    sessions_iter = iter([first_session, second_session])
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: next(sessions_iter))

    _freeze_now(monkeypatch, day_utc=5)

    await jobs.send_contribution_reminder_broadcast()
    await jobs.send_contribution_reminder_broadcast()

    assert service_mock.call_count == 1, (
        "Le service de diffusion doit être appelé exactement une fois : "
        f"{service_mock.call_count} appel(s) observé(s)."
    )
    assert first_session.commits == 1
    assert first_session.rollbacks == 0
    assert second_session.commits == 0, (
        "Le second appel ne doit pas committer : il doit être ignoré par le garde-fou."
    )
