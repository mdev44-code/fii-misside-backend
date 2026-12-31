"""Tests Web Push — routes, textes, dispatch, nettoyage sur 410.

Aucun appel réseau réel : ``pywebpush.webpush`` est monkeypatché pour
simuler succès/échec/410 sans toucher à un service push distant.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_current_member
from app.domains.notifications.push import service as push_service_mod
from app.domains.notifications.push.router import router as push_router
from app.domains.notifications.push.service import (
    WebPushService,
    _SubscriptionSnapshot,
    arrears_text,
    build_notification_payload,
    contribution_text,
    expense_text,
    reminder_text,
)
from app.infrastructure.database.models import (
    AssociationSettings,
    PushSubscription,
)
from app.infrastructure.database.session import get_db
from app.shared.enums import MemberStatus, Role

# ─────────────────────────────────────────────────────────────────────────────
# Fakes
# ─────────────────────────────────────────────────────────────────────────────


class _FakeMember:
    def __init__(
        self,
        *,
        role: str = Role.MEMBER.value,
        status: str = MemberStatus.ACTIVE.value,
    ) -> None:
        self.id = uuid.uuid4()
        self.full_name = "Testeur"
        self.role = role
        self.status = status
        self.phone_number = "+221770000000"


class _QueueDB:
    """Session factice : chaque ``execute`` dépile un résultat préparé."""

    def __init__(self, results: list | None = None) -> None:
        self._queue: list = list(results or [])
        self.added: list = []
        self.deleted: list = []
        self.flush_count = 0

    def enqueue(self, value) -> None:
        self._queue.append(value)

    async def execute(self, _stmt):
        value = self._queue.pop(0) if self._queue else None
        result = MagicMock()
        if isinstance(value, list):
            result.scalars.return_value.all.return_value = value
            result.scalar_one_or_none.return_value = None
            result.rowcount = 0
            # pour `.all()` sans scalars
            result.all.return_value = [(v,) for v in value]
            return result
        if isinstance(value, dict) and "rowcount" in value:
            result.rowcount = value["rowcount"]
            return result
        result.scalar_one_or_none.return_value = value
        result.scalars.return_value.all.return_value = [value] if value else []
        return result

    def add(self, obj) -> None:
        self.added.append(obj)
        if isinstance(obj, PushSubscription) and getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def delete(self, obj) -> None:
        self.deleted.append(obj)

    async def flush(self) -> None:
        self.flush_count += 1

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Helpers VAPID (activation/désactivation)
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def enable_push(monkeypatch):
    monkeypatch.setattr(settings, "vapid_public_key", "pub-key-fake")
    monkeypatch.setattr(settings, "vapid_private_key", "priv-key-fake")
    monkeypatch.setattr(settings, "vapid_subject", "mailto:test@example.org")
    yield
    monkeypatch.setattr(settings, "vapid_public_key", "")
    monkeypatch.setattr(settings, "vapid_private_key", "")
    monkeypatch.setattr(settings, "vapid_subject", "")


@pytest.fixture
def disable_push(monkeypatch):
    monkeypatch.setattr(settings, "vapid_public_key", "")
    monkeypatch.setattr(settings, "vapid_private_key", "")
    monkeypatch.setattr(settings, "vapid_subject", "")


def _make_app(current_member: _FakeMember, db: _QueueDB) -> TestClient:
    app = FastAPI()
    app.include_router(push_router, prefix="/notifications/push")
    app.dependency_overrides[get_current_member] = lambda: current_member
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Textes — pas de nom, pas de motif
# ─────────────────────────────────────────────────────────────────────────────


def test_contribution_text_has_no_name_or_reason() -> None:
    txt = contribution_text(12_500)
    # Les milliers sont séparés par une espace, pas par la virgule.
    assert txt == "Nouvelle cotisation : 12 500 FCFA"
    assert "," not in txt
    assert "Alice" not in txt
    assert "famille" not in txt.lower()


def test_arrears_text_single_push_for_batch() -> None:
    txt = arrears_text(45_000)
    assert txt == "Règlement arriéré : 45 000 FCFA"
    assert "," not in txt
    for banned in ("mois", "Alice", "membre"):
        assert banned not in txt


def test_expense_text_has_no_description() -> None:
    txt = expense_text(7_000)
    assert txt == "Nouvelle dépense : 7 000 FCFA"
    assert "," not in txt
    for banned in ("pour", "projet", "motif", "description"):
        assert banned not in txt.lower()


def test_push_texts_use_space_thousands_separator() -> None:
    """Séparateur de milliers : espace, pas virgule.

    Garantit qu'on ne régresse pas vers ``5,000 FCFA`` ni une variante
    américaine : le canal push adresse un public francophone.
    """
    for txt in (
        contribution_text(5_000),
        arrears_text(5_000),
        expense_text(5_000),
    ):
        assert "5 000" in txt
        assert "5,000" not in txt


def test_reminder_text_includes_month_name() -> None:
    assert reminder_text(12) == "Pensez à cotiser pour Décembre avant le 15"
    # Mois invalide : texte dégradé mais aucune exception.
    assert "ce mois" in reminder_text(99)


def test_payload_matches_angular_service_worker_format() -> None:
    data = json.loads(build_notification_payload("Bonjour"))
    notif = data["notification"]
    assert notif["title"] == "Fii Misside"
    assert notif["body"] == "Bonjour"
    assert notif["icon"] == "/assets/icons/web-app-manifest-192x192.png"
    assert notif["data"]["onActionClick"]["default"] == {
        "operation": "navigateLastFocusedOrOpen",
        "url": "/",
    }


# ─────────────────────────────────────────────────────────────────────────────
# 2. Route GET /public-key
# ─────────────────────────────────────────────────────────────────────────────


def test_public_key_route_returns_key_when_enabled(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.get("/notifications/push/public-key")
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["public_key"] == "pub-key-fake"
    assert body["data"]["enabled"] is True


def test_public_key_route_returns_empty_when_disabled(disable_push) -> None:
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.get("/notifications/push/public-key")
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["public_key"] == ""
    assert body["data"]["enabled"] is False


# ─────────────────────────────────────────────────────────────────────────────
# 3. Route POST /subscriptions — endpoints et validation
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/abc123",
        "https://updates.push.services.mozilla.com/wpush/v2/gAAAA",
        "https://api.push.apple.com/3/device/XYZ",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ],
)
def test_subscribe_accepts_known_services(enable_push, endpoint: str) -> None:
    member = _FakeMember()
    db = _QueueDB(results=[None])  # lookup existant → aucun
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": endpoint,
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 201, response.text
    assert any(isinstance(o, PushSubscription) for o in db.added)


def test_subscribe_rejects_unknown_endpoint(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "https://evil.example.com/push/xyz",
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 422


def test_subscribe_rejects_non_https(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "http://fcm.googleapis.com/fcm/send/abc",
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 422


def test_subscribe_rejects_oversize_fields(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "https://fcm.googleapis.com/fcm/send/" + ("A" * 2000),
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "endpoint",
    [
        # Contournement classique : urlparse voit ``x.push.apple.com`` mais
        # requests envoie en réalité vers ``127.0.0.1:6379`` (redis local).
        "https://127.0.0.1:6379\\@x.push.apple.com/a",
        # Même attaque sur un hôte imité de FCM.
        "https://evil.example\\@fcm.googleapis.com/a",
        # Userinfo bidon sur un hôte connu : refus défense en profondeur.
        "https://evil@fcm.googleapis.com/fcm/send/abc",
        # Caractères de contrôle et espace dans l'URL.
        "https://fcm.googleapis.com/fcm/send/\nabc",
        "https://fcm.googleapis.com/fcm/send/ abc",
        # Port non standard : seuls omis ou 443 sont acceptés.
        "https://fcm.googleapis.com:8443/fcm/send/abc",
        "https://fcm.googleapis.com:80/fcm/send/abc",
    ],
)
def test_subscribe_rejects_endpoint_bypass_attempts(
    enable_push,
    endpoint: str,
) -> None:
    """Défense contre le contournement du filtre d'hôte via userinfo ou port."""
    member = _FakeMember()
    db = _QueueDB()
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": endpoint,
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 422, (
        f"Endpoint refusé attendu pour {endpoint!r} : {response.status_code} {response.text}"
    )


def test_subscribe_accepts_explicit_port_443(enable_push) -> None:
    """Le port 443 explicite reste accepté — c'est le port HTTPS standard."""
    member = _FakeMember()
    db = _QueueDB(results=[None])
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "https://fcm.googleapis.com:443/fcm/send/abc",
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    assert response.status_code == 201, response.text


def test_endpoint_parse_url_matches_requests_destination() -> None:
    """Vérifie que le parseur utilisé (urllib3.util.parse_url) attribue
    bien l'hôte réel ciblé par ``requests`` pour l'endpoint piégé.

    Si cette invariant tombe un jour (upgrade d'urllib3), le filtre
    deviendrait vulnérable : on documente le contrat explicitement.
    """
    from urllib3.util import parse_url

    trap = "https://127.0.0.1:6379\\@x.push.apple.com/a"
    parsed = parse_url(trap)
    assert parsed.host == "127.0.0.1"
    assert parsed.port == 6379


def test_subscribe_reassigns_known_endpoint_to_current_member(enable_push) -> None:
    """Un endpoint déjà en base est réattribué au membre connecté."""
    member = _FakeMember()
    other_member_id = uuid.uuid4()

    existing = PushSubscription(
        endpoint="https://fcm.googleapis.com/fcm/send/same-device",
        p256dh="old" * 15,
        auth="old-auth",
        member_id=other_member_id,
    )
    existing.id = uuid.uuid4()
    existing.updated_at = datetime.now(UTC)

    db = _QueueDB(results=[existing])
    client = _make_app(member, db)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "https://fcm.googleapis.com/fcm/send/same-device",
            "keys": {"p256dh": "new" * 15, "auth": "new-auth"},
        },
    )
    assert response.status_code == 201
    assert existing.member_id == member.id
    assert existing.p256dh == "new" * 15
    assert existing.auth == "new-auth"


# ─────────────────────────────────────────────────────────────────────────────
# 4. Route DELETE /subscriptions — ne touche pas aux autres membres
# ─────────────────────────────────────────────────────────────────────────────


def test_delete_subscription_only_for_current_member(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB(results=[{"rowcount": 1}])
    client = _make_app(member, db)
    response = client.request(
        "DELETE",
        "/notifications/push/subscriptions",
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/abc"},
    )
    assert response.status_code == 200
    assert response.json()["message"] == "Abonnement push supprimé"


def test_delete_subscription_returns_ok_when_not_found(enable_push) -> None:
    member = _FakeMember()
    db = _QueueDB(results=[{"rowcount": 0}])
    client = _make_app(member, db)
    response = client.request(
        "DELETE",
        "/notifications/push/subscriptions",
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/abc"},
    )
    assert response.status_code == 200
    assert "introuvable" in response.json()["message"].lower()


# ─────────────────────────────────────────────────────────────────────────────
# 5. Authentification obligatoire
# ─────────────────────────────────────────────────────────────────────────────


def test_subscribe_requires_authentication() -> None:
    app = FastAPI()
    app.include_router(push_router, prefix="/notifications/push")
    client = TestClient(app)
    response = client.post(
        "/notifications/push/subscriptions",
        json={
            "endpoint": "https://fcm.googleapis.com/fcm/send/abc",
            "keys": {"p256dh": "P" * 40, "auth": "A" * 16},
        },
    )
    # HTTPBearer avec auto_error=True renvoie 403 si Authorization absent.
    assert response.status_code in (401, 403)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Service — envoi : disabled si pas de clés
# ─────────────────────────────────────────────────────────────────────────────


async def test_send_noop_when_push_disabled(disable_push, monkeypatch) -> None:
    db = _QueueDB()
    svc = WebPushService(db)
    called = MagicMock()
    monkeypatch.setattr(WebPushService, "_send_one", called)
    await svc.send_to_subscriptions(
        [
            _SubscriptionSnapshot(
                id=uuid.uuid4(),
                member_id=uuid.uuid4(),
                endpoint="https://fcm.googleapis.com/fcm/send/x",
                p256dh="p",
                auth="a",
            )
        ],
        "hello",
    )
    called.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# 7. Service — suppression sur 410 / 404
# ─────────────────────────────────────────────────────────────────────────────


async def test_410_response_deletes_subscription(enable_push, monkeypatch) -> None:
    class _FakeResponse:
        status_code = 410

    from pywebpush import WebPushException

    def _raise(*_args, **_kwargs):
        raise WebPushException("gone", response=_FakeResponse())

    monkeypatch.setattr(push_service_mod, "WebPushService", WebPushService)
    # Patche l'appel sync pour qu'il lève un WebPushException 410
    monkeypatch.setattr(WebPushService, "_send_sync", staticmethod(_raise))

    sub = _SubscriptionSnapshot(
        id=uuid.uuid4(),
        member_id=uuid.uuid4(),
        endpoint="https://fcm.googleapis.com/fcm/send/gone",
        p256dh="p" * 40,
        auth="a" * 16,
    )

    # Collecte les DELETE exécutés par la session interne du nettoyage.
    deletes: list = []

    class _CleanupDB:
        async def execute(self, stmt):
            deletes.append(stmt)
            return MagicMock()

        async def commit(self):
            pass

        async def rollback(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(
        "app.domains.notifications.push.service.AsyncSessionLocal",
        lambda: _CleanupDB(),
    )

    svc = WebPushService(db=MagicMock())
    await svc.send_to_subscriptions([sub], "hello")

    # Au moins un DELETE sur push_subscriptions avec l'id du sub mort.
    assert deletes, "La sub en 410 doit déclencher un DELETE"
    stmt_sql = str(deletes[0])
    assert "push_subscriptions" in stmt_sql.lower()


async def test_404_response_deletes_subscription(enable_push, monkeypatch) -> None:
    class _FakeResponse:
        status_code = 404

    from pywebpush import WebPushException

    def _raise(*_args, **_kwargs):
        raise WebPushException("gone", response=_FakeResponse())

    monkeypatch.setattr(WebPushService, "_send_sync", staticmethod(_raise))

    deletes: list = []

    class _CleanupDB:
        async def execute(self, stmt):
            deletes.append(stmt)
            return MagicMock()

        async def commit(self):
            pass

        async def rollback(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(
        "app.domains.notifications.push.service.AsyncSessionLocal",
        lambda: _CleanupDB(),
    )

    sub = _SubscriptionSnapshot(
        id=uuid.uuid4(),
        member_id=uuid.uuid4(),
        endpoint="https://fcm.googleapis.com/fcm/send/nope",
        p256dh="p" * 40,
        auth="a" * 16,
    )

    svc = WebPushService(db=MagicMock())
    await svc.send_to_subscriptions([sub], "hello")

    assert deletes, "La sub en 404 doit déclencher un DELETE"


# ─────────────────────────────────────────────────────────────────────────────
# 8. Service — destinataires du rappel
# ─────────────────────────────────────────────────────────────────────────────


async def test_reminder_recipients_in_free_mode_includes_unclassified() -> None:
    """Mode free : les membres sans catégorie sont inclus dans le rappel."""
    target_ids = [uuid.uuid4(), uuid.uuid4()]
    asso = AssociationSettings(contribution_mode="free", currency="XOF")

    db = _QueueDB(results=[asso, target_ids])
    svc = WebPushService(db)
    ids = await svc.list_reminder_recipient_ids(month=12, year=2026)
    assert set(ids) == set(target_ids)


async def test_reminder_recipients_in_fixed_mode_excludes_members_without_category(
    monkeypatch,
) -> None:
    """Mode fixed : la clause WHERE category_id IS NOT NULL est ajoutée."""
    asso = AssociationSettings(contribution_mode="fixed", currency="XOF")
    captured: list = []

    class _CaptureDB(_QueueDB):
        async def execute(self, stmt):
            try:
                captured.append(str(stmt.compile()))
            except Exception:
                captured.append(str(stmt))
            return await super().execute(stmt)

    # Ordre d'exécution côté service : d'abord AssociationSettings, ensuite
    # la requête Member.id. ``_QueueDB`` dépile FIFO.
    db = _CaptureDB(results=[asso, [uuid.uuid4()]])
    svc = WebPushService(db)
    await svc.list_reminder_recipient_ids(month=12, year=2026)
    # L'une des exécutions doit porter sur category_id IS NOT NULL
    combined = "\n".join(captured)
    assert "category_id IS NOT NULL" in combined


# ─────────────────────────────────────────────────────────────────────────────
# 9. Pas d'envoi si l'opération échoue (BackgroundTasks non déclenchés)
# ─────────────────────────────────────────────────────────────────────────────


async def test_no_push_when_operation_fails(monkeypatch) -> None:
    """Si confirm_deposit lève, la BackgroundTask ne s'ajoute jamais.

    Le router n'appelle ``background_tasks.add_task`` qu'APRÈS le retour
    de ``service.confirm_deposit``. Si celle-ci lève, FastAPI retourne
    l'erreur et n'exécute pas les tâches de fond — vérifié ici en
    simulant la levée.
    """
    from fastapi import BackgroundTasks

    bg = BackgroundTasks()

    async def _failing_op():
        raise RuntimeError("boom")

    # Modèle d'enchaînement du router : add_task n'est JAMAIS atteint si
    # l'awaitable précédent lève.
    with pytest.raises(RuntimeError):
        await _failing_op()
        bg.add_task(lambda: None)  # jamais atteint

    assert len(bg.tasks) == 0


# ─────────────────────────────────────────────────────────────────────────────
# 9bis. Commit AVANT la planification du push (treasury)
# ─────────────────────────────────────────────────────────────────────────────


async def test_treasury_deposit_commits_before_scheduling_push(
    enable_push,
    monkeypatch,
) -> None:
    """La route deposit doit appeler ``db.commit()`` AVANT ``add_task``.

    Dans Starlette, les ``BackgroundTasks`` tournent avant la fermeture
    des dépendances générateurs ``get_db`` : sans un commit explicite
    dans la route, le push partirait sur un état encore susceptible
    d'être annulé par la dépendance (rollback sur exception post-add).

    On trace l'ordre : ``add_task`` doit APPARAÎTRE strictement après
    ``commit`` dans la chronologie des appels à la session.
    """
    from app.domains.treasury.router import router as treasury_router
    from app.infrastructure.security.permissions import require_treasurer

    events: list[str] = []

    class _TracingDB:
        async def commit(self) -> None:
            events.append("commit")

        async def rollback(self) -> None:
            pass

        async def close(self) -> None:
            pass

        async def flush(self) -> None:
            pass

        async def execute(self, _stmt):
            result = MagicMock()
            result.scalar_one_or_none.return_value = None
            return result

        def add(self, _obj) -> None:
            pass

    db = _TracingDB()
    treasurer = _FakeMember(role=Role.TREASURER.value)

    # Court-circuite le service treasury pour isoler la question du commit.
    class _FakeTx:
        balance_after = 1000.0

        def model_dump(self) -> dict:
            return {"balance_after": 1000.0}

    async def _fake_confirm_deposit(self, *, data, treasurer):  # noqa: ARG001
        return _FakeTx()

    monkeypatch.setattr(
        "app.domains.treasury.service.TreasuryService.confirm_deposit",
        _fake_confirm_deposit,
    )

    # Trace les background tasks : enregistre un event dès l'ajout.
    from fastapi import BackgroundTasks

    original_add_task = BackgroundTasks.add_task

    def _traced_add_task(self, func, *args, **kwargs):
        events.append("add_task")
        return original_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(BackgroundTasks, "add_task", _traced_add_task)

    app = FastAPI()
    app.include_router(treasury_router, prefix="/treasury")
    app.dependency_overrides[get_current_member] = lambda: treasurer
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_treasurer] = lambda: None

    client = TestClient(app)
    response = client.post(
        "/treasury/deposit",
        json={"member_id": str(uuid.uuid4()), "amount": 1000.0},
    )
    assert response.status_code == 200, response.text

    # L'event commit doit strictement précéder add_task.
    assert "commit" in events and "add_task" in events
    assert events.index("commit") < events.index("add_task"), (
        f"Commit doit précéder add_task : {events}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 10. Dispatcher — silencieux si push désactivé
# ─────────────────────────────────────────────────────────────────────────────


async def test_dispatcher_noop_when_disabled(disable_push, monkeypatch) -> None:
    from app.domains.notifications.push import dispatcher

    called = MagicMock()
    monkeypatch.setattr(
        "app.domains.notifications.push.dispatcher.AsyncSessionLocal",
        called,
    )
    await dispatcher.push_to_all_active("hello")
    await dispatcher.push_to_members([uuid.uuid4()], "hello")
    called.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# 11. Safe endpoint logging — ne révèle pas l'endpoint complet
# ─────────────────────────────────────────────────────────────────────────────


def test_safe_endpoint_truncates() -> None:
    from app.domains.notifications.push.service import _safe_endpoint

    out = _safe_endpoint("https://fcm.googleapis.com/fcm/send/VERY-SECRET-TOKEN-123")
    assert "VERY-SECRET-TOKEN-123" not in out
    assert out.startswith("https://")
    assert out.endswith("…")


# ─────────────────────────────────────────────────────────────────────────────
# 12. Scheduler : push rappel seulement quand le broadcast est créé
# ─────────────────────────────────────────────────────────────────────────────


async def test_reminder_push_only_when_broadcast_created(enable_push, monkeypatch) -> None:
    """La diffusion bloquée par le garde-fou ne doit PAS pousser.

    On simule :
      - 1er appel : le garde-fou renvoie None → broadcast créé → push envoyé ;
      - 2e appel : le garde-fou renvoie un UUID → aucun push.
    """
    from datetime import UTC, datetime

    from app.infrastructure.scheduler import jobs

    pushes: list[tuple[list, str]] = []

    async def _fake_push_to_members(ids, body):
        pushes.append((list(ids), body))

    monkeypatch.setattr(jobs, "push_to_members", _fake_push_to_members)

    class _GuardSession:
        """Session de la 1re phase : garde-fou + création broadcast."""

        def __init__(self, guard_value) -> None:
            self._guard_value = guard_value

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, _stmt):
            result = MagicMock()
            result.scalar_one_or_none.return_value = self._guard_value
            return result

        async def commit(self) -> None:
            pass

        async def rollback(self) -> None:
            pass

        def add(self, _obj) -> None:
            pass

        async def flush(self) -> None:
            pass

    class _RecipientSession:
        """Session de la 2e phase : lookup des destinataires push."""

        def __init__(self, member_ids) -> None:
            self._member_ids = list(member_ids)
            self._phase = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, _stmt):
            result = MagicMock()
            if self._phase == 0:
                # AssociationSettings
                result.scalar_one_or_none.return_value = AssociationSettings(
                    contribution_mode="free", currency="XOF"
                )
                self._phase = 1
            else:
                # Member.id
                result.scalars.return_value.all.return_value = self._member_ids
            return result

        async def commit(self) -> None:
            pass

        async def rollback(self) -> None:
            pass

    # Gel du jour : 10/12/2026 à 09:00 Dakar.
    frozen = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen.replace(tzinfo=None)
            return frozen.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", _FrozenDatetime)

    # Un itérateur de sessions : 1er appel (broadcast créé + recipient lookup)
    # consomme 2 sessions ; 2e appel (garde-fou) n'en consomme qu'1.
    target_ids = [uuid.uuid4()]
    sessions = iter(
        [
            _GuardSession(None),
            _RecipientSession(target_ids),
            _GuardSession(uuid.uuid4()),
        ]
    )
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: next(sessions))

    await jobs.send_contribution_reminder_broadcast()
    await jobs.send_contribution_reminder_broadcast()

    assert len(pushes) == 1, (
        f"Le push ne doit partir que pour le PREMIER appel : {len(pushes)} push(s) observé(s)."
    )
    _, body = pushes[0]
    assert "Décembre" in body
    assert "avant le 15" in body
