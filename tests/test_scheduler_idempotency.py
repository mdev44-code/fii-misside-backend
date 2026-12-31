"""
Tests du job de rappel mensuel de cotisation.

Comportements couverts :

1. Envoi uniquement le 1er et le 10 du mois (Africa/Dakar).
2. Aucun envoi les 2, 9, 11 et 15 (jours hors liste).
3. Protection contre le double envoi le même jour (garde-fou
   d'idempotence déjà en place pendant un déploiement Render).
4. Le texte diffusé ne contient AUCUN montant, même en mode ``fixed``
   avec un ``fixed_amount`` renseigné en base (``AssociationSettings``).

La session DB, le service de notifications et ``datetime.now`` sont
mockés : les tests se concentrent sur la logique du job, pas sur SQL.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.config import settings
from app.domains.notifications.service import NotificationService
from app.infrastructure.scheduler import jobs


@pytest.fixture(autouse=True)
def _disable_push(monkeypatch):
    """Les tests de ce fichier ciblent la logique de broadcast in-app.

    Le canal Web Push est ajouté au job de rappel après le commit : on
    le désactive via les clés VAPID pour que le planificateur ne touche
    plus à ``AsyncSessionLocal`` après la création du broadcast — sinon
    la fausse session FIFO de ces tests déborderait.
    """
    monkeypatch.setattr(settings, "vapid_public_key", "")
    monkeypatch.setattr(settings, "vapid_private_key", "")
    monkeypatch.setattr(settings, "vapid_subject", "")


class _FakeAsyncSession:
    """Session factice : chaque ``execute()`` dépile une valeur préchargée
    et la renvoie via ``.scalar_one_or_none()``."""

    def __init__(self, execute_returns: list) -> None:
        self._queue = list(execute_returns)
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.added: list = []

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

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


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


@pytest.mark.parametrize("day", [2, 9, 11, 15])
async def test_no_broadcast_outside_scheduled_days(monkeypatch, day: int) -> None:
    """Jours hors liste [1, 10] → aucune session, aucun broadcast."""

    service_mock = AsyncMock()
    monkeypatch.setattr(
        "app.domains.notifications.service.NotificationService."
        "send_contribution_reminder_broadcast",
        service_mock,
    )

    session_factory = MagicMock()
    monkeypatch.setattr(jobs, "AsyncSessionLocal", session_factory)

    _freeze_now(monkeypatch, day_utc=day)

    await jobs.send_contribution_reminder_broadcast()

    service_mock.assert_not_called()
    session_factory.assert_not_called()


@pytest.mark.parametrize("day", [1, 10])
async def test_broadcast_sent_on_scheduled_days(monkeypatch, day: int) -> None:
    """Le 1er et le 10 → une diffusion est bien créée."""

    service_mock = AsyncMock()
    monkeypatch.setattr(
        "app.domains.notifications.service.NotificationService."
        "send_contribution_reminder_broadcast",
        service_mock,
    )

    # Guard renvoie None (rien encore dans la journée).
    session = _FakeAsyncSession(execute_returns=[None])
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: session)

    _freeze_now(monkeypatch, day_utc=day)

    await jobs.send_contribution_reminder_broadcast()

    assert service_mock.call_count == 1
    # Mois et année doivent être ceux du jour gelé (décembre 2026).
    kwargs = service_mock.call_args.kwargs
    assert kwargs["month"] == 12
    assert kwargs["year"] == 2026
    # Plus de paramètre ``amount`` : le texte n'affiche plus de montant.
    assert "amount" not in kwargs
    assert session.commits == 1
    assert session.rollbacks == 0


async def test_two_calls_same_day_produce_one_broadcast(monkeypatch) -> None:
    """Deux appels le jour 10 → une seule diffusion créée (garde-fou)."""

    service_mock = AsyncMock()
    monkeypatch.setattr(
        "app.domains.notifications.service.NotificationService."
        "send_contribution_reminder_broadcast",
        service_mock,
    )

    # 1er appel : guard renvoie None (rien encore).
    # 2e appel : guard renvoie un UUID → une diffusion existe déjà, skip.
    first_session = _FakeAsyncSession(execute_returns=[None])
    second_session = _FakeAsyncSession(execute_returns=[uuid4()])
    sessions_iter = iter([first_session, second_session])
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: next(sessions_iter))

    _freeze_now(monkeypatch, day_utc=10)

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


def test_reminder_text_never_includes_amount_in_fixed_mode() -> None:
    """Mode ``fixed`` + ``fixed_amount`` en base → aucun montant dans le texte.

    On exerce directement le service de notification pour couvrir le cas
    où l'ancien chemin aurait pu injecter ``amount`` : plus aucun code
    appelant ne doit faire fuiter de montant dans le rappel.
    """
    service = NotificationService(db=MagicMock())
    text = service._contribution_reminder_text(month=12, year=2026)

    assert text == (
        "Rappel : la période de cotisation pour Décembre 2026 "
        "est ouverte. Pensez à cotiser avant le 15 !"
    )
    # Aucun montant ne doit apparaître dans le texte.
    assert "FCFA" not in text
    assert "Montant" not in text
    assert "5000" not in text
    assert "5 000" not in text
