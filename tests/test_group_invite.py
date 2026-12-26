"""Tests des routes d'invitation groupée côté base de données.

On vérifie ici que ``AuthService.validate_group_token`` et
``AuthService.register_from_group`` passent exclusivement par la table
``group_invitations`` (plus de Redis) et qu'elles respectent :

1. l'expiration (``expires_at`` dépassée) ;
2. la désactivation manuelle (``is_active = False``) ;
3. le plafond d'utilisations (``use_count >= max_uses``) ;
4. le verrou ligne au moment de l'inscription (``SELECT … FOR UPDATE``) ;
5. le rôle imposé à ``member`` quel que soit ``invite.default_role`` ;
6. l'incrément de ``use_count`` à chaque inscription réussie ;
7. le rejet, à la création du lien, de tout rôle autre que ``member``.

La couche DB est stubbée par un ``_FakeDb`` minimal qui renvoie une
suite de résultats prévisibles pour ``execute(...)``. ``_create_tokens_for``
et ``_log`` sont mockés par des ``AsyncMock`` pour isoler la logique
étudiée de la génération JWT et de l'audit.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.auth.schemas import RegisterFromGroupRequest
from app.domains.auth.service import AuthService
from app.domains.members.schemas import CreateGroupInviteRequest
from app.domains.members.service import MemberService
from app.infrastructure.database.models import GroupInvitation, Member
from app.shared.enums import MemberStatus, Role
from app.shared.exceptions import BusinessRuleError, ConflictError, InvalidTokenError

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeDb:
    """Stub minimaliste de ``AsyncSession`` pour le service.

    ``results`` fournit, dans l'ordre, ce que chaque ``execute(...)`` doit
    renvoyer via ``scalar_one_or_none()``. Les ``Select`` passés sont
    conservés : les tests inspectent ``executed_queries`` pour vérifier
    l'usage de ``with_for_update()`` et pour inspecter les ``where``.
    """

    def __init__(self, *results: object) -> None:
        self._results = list(results)
        self.executed_queries: list[object] = []
        self.added: list[object] = []
        self.flush_calls = 0

    async def execute(self, query):
        self.executed_queries.append(query)
        if not self._results:
            raise AssertionError("Appel execute() inattendu : plus de résultat prévu.")
        return _FakeResult(self._results.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flush_calls += 1
        # SQLAlchemy ``server_default=func.now()`` pose ``created_at`` au
        # moment du flush en prod. Notre fake ne touche pas PostgreSQL :
        # on le simule pour que ``from_model`` ne plante pas.
        now = datetime.now(UTC)
        for obj in self.added:
            if getattr(obj, "created_at", None) is None:
                try:
                    obj.created_at = now
                except AttributeError:
                    pass


def _build_auth_service(*results: object) -> tuple[AuthService, _FakeDb]:
    """Fabrique un AuthService dont la DB et les dépendances externes
    sont remplacées par des stubs."""
    db = _FakeDb(*results)
    svc = AuthService(db=db)  # type: ignore[arg-type]
    svc._create_tokens_for = AsyncMock(return_value=MagicMock(name="TokenResponse"))
    svc._log = AsyncMock(return_value=None)
    return svc, db


def _make_invite(
    *,
    is_active: bool = True,
    expires_at: datetime | None = None,
    max_uses: int | None = None,
    use_count: int = 0,
    default_role: str = Role.MEMBER.value,
    label: str | None = "Groupe WhatsApp",
) -> GroupInvitation:
    invite = GroupInvitation()
    invite.id = uuid.uuid4()
    invite.token = "tok-" + uuid.uuid4().hex
    invite.created_by = uuid.uuid4()
    invite.default_role = default_role
    invite.label = label
    invite.expires_at = expires_at or (datetime.now(UTC) + timedelta(days=1))
    invite.max_uses = max_uses
    invite.use_count = use_count
    invite.is_active = is_active
    return invite


def _register_payload(
    *,
    token: str,
    email: str | None = None,
) -> RegisterFromGroupRequest:
    return RegisterFromGroupRequest(
        group_token=token,
        full_name="Mamadou Diallo",
        phone_number="+221771234567",
        email=email,
        password="Str0ngP@ssword!",
    )


# ─────────────────────────────────────────────────────────────────────────────
# validate_group_token — lecture seule, pas de verrou
# ─────────────────────────────────────────────────────────────────────────────


async def test_validate_unknown_token_returns_invalid() -> None:
    svc, _db = _build_auth_service(None)

    result = await svc.validate_group_token("missing")

    assert result.is_valid is False
    assert "invalide" in result.message.lower() or "n'existe" in result.message.lower()
    # La validation ne verrouille jamais la ligne : c'est une lecture.
    assert _db.executed_queries[0]._for_update_arg is None


async def test_validate_expired_token_returns_invalid() -> None:
    invite = _make_invite(expires_at=datetime.now(UTC) - timedelta(hours=1))
    svc, _db = _build_auth_service(invite)

    result = await svc.validate_group_token(invite.token)

    assert result.is_valid is False
    assert "expiré" in result.message.lower()
    # Rôle toujours annoncé member : le lien ne peut donner que ça.
    assert result.default_role == Role.MEMBER.value


async def test_validate_deactivated_token_returns_invalid() -> None:
    invite = _make_invite(is_active=False)
    svc, _db = _build_auth_service(invite)

    result = await svc.validate_group_token(invite.token)

    assert result.is_valid is False
    assert "désactivé" in result.message.lower()


async def test_validate_quota_reached_returns_invalid() -> None:
    invite = _make_invite(max_uses=3, use_count=3)
    svc, _db = _build_auth_service(invite)

    result = await svc.validate_group_token(invite.token)

    assert result.is_valid is False
    assert "maximum" in result.message.lower()


async def test_validate_valid_token_advertises_member_role_only() -> None:
    # Même si le lien stocke historiquement un autre rôle, la validation
    # annonce toujours « member » : c'est le seul rôle qu'il peut conférer.
    invite = _make_invite(default_role="admin")
    svc, _db = _build_auth_service(invite)

    result = await svc.validate_group_token(invite.token)

    assert result.is_valid is True
    assert result.default_role == Role.MEMBER.value


# ─────────────────────────────────────────────────────────────────────────────
# register_from_group — verrou + validations + forçage du rôle
# ─────────────────────────────────────────────────────────────────────────────


async def test_register_locks_invite_row() -> None:
    invite = _make_invite()
    # 1er execute : GroupInvitation (sous verrou) ; 2e : lookup phone (None)
    svc, db = _build_auth_service(invite, None)

    await svc.register_from_group(_register_payload(token=invite.token))

    # Le SELECT sur GroupInvitation DOIT être posé avec FOR UPDATE pour
    # qu'une inscription concurrente ne puisse pas dépasser max_uses.
    assert db.executed_queries[0]._for_update_arg is not None


async def test_register_rejects_expired_token() -> None:
    invite = _make_invite(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    svc, _db = _build_auth_service(invite)

    with pytest.raises(InvalidTokenError) as exc_info:
        await svc.register_from_group(_register_payload(token=invite.token))

    assert "expiré" in exc_info.value.message.lower()


async def test_register_rejects_deactivated_token() -> None:
    invite = _make_invite(is_active=False)
    svc, _db = _build_auth_service(invite)

    with pytest.raises(InvalidTokenError) as exc_info:
        await svc.register_from_group(_register_payload(token=invite.token))

    assert "désactivé" in exc_info.value.message.lower()


async def test_register_rejects_when_max_uses_reached() -> None:
    invite = _make_invite(max_uses=2, use_count=2)
    svc, _db = _build_auth_service(invite)

    with pytest.raises(BusinessRuleError) as exc_info:
        await svc.register_from_group(_register_payload(token=invite.token))

    assert "maximum" in exc_info.value.message.lower()


async def test_register_rejects_duplicate_phone() -> None:
    invite = _make_invite()
    existing = MagicMock(spec=Member)
    svc, _db = _build_auth_service(invite, existing)

    with pytest.raises(ConflictError):
        await svc.register_from_group(_register_payload(token=invite.token))


async def test_register_forces_member_role_even_if_invite_default_is_admin() -> None:
    # Défense en profondeur : un lien historique créé avant la règle, avec
    # default_role=admin, ne doit PAS attribuer admin au nouvel inscrit.
    invite = _make_invite(default_role="admin")
    svc, db = _build_auth_service(invite, None)

    await svc.register_from_group(_register_payload(token=invite.token))

    created = next(obj for obj in db.added if isinstance(obj, Member))
    assert created.role is Role.MEMBER
    assert created.status is MemberStatus.ACTIVE


async def test_register_increments_use_count() -> None:
    invite = _make_invite(use_count=5)
    svc, _db = _build_auth_service(invite, None)

    await svc.register_from_group(_register_payload(token=invite.token))

    assert invite.use_count == 6


async def test_register_still_opens_session() -> None:
    invite = _make_invite()
    svc, _db = _build_auth_service(invite, None)

    await svc.register_from_group(_register_payload(token=invite.token))

    # Le flux d'inscription appelle bien la fabrique de jetons.
    svc._create_tokens_for.assert_awaited_once()


# ─────────────────────────────────────────────────────────────────────────────
# create_group_invite — un lien de groupe ne crée que du « member »
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["admin", "manager", "treasurer"])
async def test_create_group_invite_rejects_privileged_role(role: str) -> None:
    svc = MemberService(db=MagicMock())
    creator = MagicMock(spec=Member)
    data = CreateGroupInviteRequest(default_role=role, expires_in_hours=24)

    with pytest.raises(BusinessRuleError) as exc_info:
        await svc.create_group_invite(data, created_by=creator)

    assert "member" in exc_info.value.message.lower()


async def test_create_group_invite_accepts_member_role() -> None:
    db = _FakeDb()
    svc = MemberService(db=db)  # type: ignore[arg-type]
    creator = MagicMock(spec=Member)
    creator.id = uuid.uuid4()
    data = CreateGroupInviteRequest(
        default_role=Role.MEMBER.value,
        expires_in_hours=24,
        max_uses=10,
    )

    result = await svc.create_group_invite(data, created_by=creator)

    assert result.default_role == Role.MEMBER.value
    added_invite = next(obj for obj in db.added if isinstance(obj, GroupInvitation))
    assert added_invite.max_uses == 10
    assert added_invite.use_count == 0
    assert added_invite.is_active is True
