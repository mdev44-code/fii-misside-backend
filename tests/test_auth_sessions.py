"""Tests des sessions par appareil (``app/domains/auth/sessions.py``).

Objectifs couverts :

1. Isolation entre appareils : fermer la session A n'affecte pas B.
2. ``logout`` invalide le jeton d'accès immédiatement (session effacée).
3. Expiration par inactivité : si la session Redis a disparu, 401.
4. Endpoints passifs : le TTL n'est PAS prolongé.
5. Détection de réutilisation d'un refresh token : révocation globale.
6. Tolérance de 10 secondes : jeton précédent redonne le courant.
7. Changement de mot de passe : révoque toutes les sessions SAUF la
   courante.
8. Réinitialisation de mot de passe : révoque toutes les sessions.
9. Un membre ne peut pas révoquer la session d'un autre.

La couche Redis est mockée via la fixture ``fake_redis``
(cf. ``tests/conftest.py``). La couche BDD de ``AuthService`` est
remplacée par des ``AsyncMock``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.domains.auth.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    ResetPasswordRequest,
)
from app.domains.auth.service import AuthService, hash_password
from app.domains.auth.sessions import (
    SessionStore,
    compute_idle_ttl_seconds,
    session_store,
)
from app.infrastructure.cache.redis import CacheKeys, cache_get, cache_set
from app.infrastructure.security.jwt import decode_token
from app.shared.enums import MemberStatus, Role
from app.shared.exceptions import (
    InvalidTokenError,
    NotFoundError,
    UnauthorizedError,
)


class _FakeMember:
    """Objet Member minimal — assez complet pour AuthService."""

    def __init__(
        self,
        *,
        member_id: str = "11111111-1111-1111-1111-111111111111",
        password: str = "Str0ngP@ssword!",
        role: str = Role.MEMBER.value,
        status: str = MemberStatus.ACTIVE,
        full_name: str = "Alice",
    ) -> None:
        self.id = member_id
        self.full_name = full_name
        self.role = role
        self.status = status
        self.password_hash = hash_password(password)


def _service(member: _FakeMember | None) -> AuthService:
    svc = AuthService(db=MagicMock())
    svc._get_by_identifier = AsyncMock(return_value=member)
    svc._load_member = AsyncMock(return_value=member)
    svc._log = AsyncMock(return_value=None)
    return svc


# ─────────────────────────────────────────────────────────────────────────────
# 1 — isolation entre appareils
# ─────────────────────────────────────────────────────────────────────────────


async def test_two_devices_have_independent_sessions(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    req = LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!")

    tokens_a = await svc.login(req, user_agent="Chrome")
    tokens_b = await svc.login(req, user_agent="Firefox")

    sid_a = decode_token(tokens_a.access_token)["sid"]
    sid_b = decode_token(tokens_b.access_token)["sid"]
    assert sid_a != sid_b

    # Les deux sessions existent dans Redis.
    assert await session_store.get(sid_a) is not None
    assert await session_store.get(sid_b) is not None

    # Fermer A ne touche pas B.
    await svc.logout(tokens_a.refresh_token)
    assert await session_store.get(sid_a) is None
    assert await session_store.get(sid_b) is not None


# ─────────────────────────────────────────────────────────────────────────────
# 2 — logout invalide le jeton d'accès immédiatement
# ─────────────────────────────────────────────────────────────────────────────


async def test_logout_invalidates_access_token_now(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # La session existe au moment où l'access token serait validé par
    # get_current_member.
    assert await session_store.get(sid) is not None

    await svc.logout(tokens.refresh_token)
    # get_current_member s'appuie sur session_store.get → None = 401.
    assert await session_store.get(sid) is None


async def test_logout_accepts_expired_refresh_token(fake_redis) -> None:
    """Le logout doit fonctionner même si le refresh token a expiré.

    Le jti reste contrôlé : on forge un token expiré avec le JTI
    COURANT de la session pour simuler un client qui a attendu avant
    de cliquer « se déconnecter ».
    """
    import jwt as _jwt

    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]
    session = await session_store.get(sid)

    expired = _jwt.encode(
        {
            "sub": member.id,
            "sid": sid,
            "jti": session.refresh_jti,
            "type": "refresh",
            "iat": datetime.now(UTC) - timedelta(days=100),
            "exp": datetime.now(UTC) - timedelta(days=1),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    await svc.logout(expired)
    assert await session_store.get(sid) is None


async def test_logout_refuses_ancient_jti_without_touching_session(fake_redis) -> None:
    """Un jti ni courant ni précédent est refusé sans révoquer la session."""
    import jwt as _jwt

    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # Jeton bien signé, bon sid, mais jti inconnu de la session.
    rogue = _jwt.encode(
        {
            "sub": member.id,
            "sid": sid,
            "jti": "forged-jti",
            "type": "refresh",
            "iat": datetime.now(UTC),
            "exp": datetime.now(UTC) + timedelta(days=1),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    with pytest.raises(InvalidTokenError):
        await svc.logout(rogue)

    # La session courante survit : l'attaquant ne peut pas la tuer.
    assert await session_store.get(sid) is not None


async def test_logout_rejects_access_token_in_body(fake_redis) -> None:
    """Un jeton de type ``access`` ne doit JAMAIS déclencher un logout
    (decode_refresh_token_allow_expired exige type == 'refresh')."""
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # Un access token au bon format, bien signé, mais type=access.
    await svc.logout(tokens.access_token)
    # Rien n'est révoqué : l'ignorance est silencieuse.
    assert await session_store.get(sid) is not None


async def test_get_current_member_fails_closed_on_redis_error(fake_redis) -> None:
    """Si Redis lève pendant la lecture de la session → 401 (fail-closed)."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from app.dependencies import get_current_member

    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )

    async def boom(_key):  # noqa: D401 — short helper
        raise RedisConnectionError("Redis is down")

    fake_redis.hgetall = boom

    db = MagicMock()
    creds = MagicMock(credentials=tokens.access_token)
    req = MagicMock()
    req.url.path = "/api/v1/members/me"
    req.state = MagicMock()

    with pytest.raises(UnauthorizedError):
        await get_current_member(request=req, credentials=creds, db=db)


# ─────────────────────────────────────────────────────────────────────────────
# 3 — expiration par inactivité
# ─────────────────────────────────────────────────────────────────────────────


async def test_refresh_fails_when_session_expired(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # Simule la disparition de la session (TTL d'inactivité atteint).
    fake_redis.expire_now(CacheKeys.session(sid))

    with pytest.raises(InvalidTokenError):
        await svc.refresh(tokens.refresh_token)


# ─────────────────────────────────────────────────────────────────────────────
# 4 — endpoint passif : pas d'extension de TTL
# ─────────────────────────────────────────────────────────────────────────────


async def test_passive_path_does_not_extend_ttl(fake_redis, monkeypatch) -> None:
    from app.dependencies import get_current_member

    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # On fige le TTL de la session à une valeur distinctive.
    await fake_redis.expire(CacheKeys.session(sid), 42)

    # DB mockée pour renvoyer notre membre.
    db = MagicMock()
    exec_result = MagicMock()
    exec_result.scalar_one_or_none = MagicMock(return_value=member)
    db.execute = AsyncMock(return_value=exec_result)

    creds = MagicMock(credentials=tokens.access_token)

    # Requête vers un chemin PASSIF (compteur de notifs).
    passive = next(iter(settings.passive_paths_set))
    req = MagicMock()
    req.url.path = passive
    req.state = MagicMock()

    await get_current_member(request=req, credentials=creds, db=db)
    # TTL inchangé : l'endpoint passif ne doit pas déclencher touch().
    assert await fake_redis.ttl(CacheKeys.session(sid)) == 42

    # Sur un chemin NON passif, le TTL est remis à idle_ttl_seconds (7 j
    # par défaut pour un membre simple).
    req.url.path = "/api/v1/members/me"
    await get_current_member(request=req, credentials=creds, db=db)
    assert await fake_redis.ttl(CacheKeys.session(sid)) == compute_idle_ttl_seconds(
        Role.MEMBER.value
    )


# ─────────────────────────────────────────────────────────────────────────────
# 5 — détection de réutilisation d'un refresh token
# ─────────────────────────────────────────────────────────────────────────────


async def test_refresh_reuse_detection_revokes_session(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    original = tokens.refresh_token

    # Une première rotation réussie fait avancer jti_current.
    rotated1 = await svc.refresh(original)
    # Une SECONDE rotation (hors fenêtre de tolérance) fait avancer encore.
    sid = decode_token(rotated1.access_token)["sid"]
    session = await session_store.get(sid)
    # On « vieillit » la rotation d'une minute pour sortir de la tolérance.
    await fake_redis.hset(
        CacheKeys.session(sid),
        "last_rotation_at",
        (session.last_rotation_at - timedelta(minutes=1)).isoformat(),
    )
    await svc.refresh(rotated1.refresh_token)

    # Maintenant, rejouer le tout premier refresh → réutilisation détectée.
    with pytest.raises(InvalidTokenError):
        await svc.refresh(original)
    assert await session_store.get(sid) is None


# ─────────────────────────────────────────────────────────────────────────────
# 6 — tolérance de 10 secondes
# ─────────────────────────────────────────────────────────────────────────────


async def test_refresh_grace_window_returns_current_token(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    original = tokens.refresh_token
    rotated = await svc.refresh(original)

    # L'original est maintenant le jti « précédent » : rejouer dans la
    # fenêtre de 10 s doit renvoyer le jeton courant (pas de nouvelle
    # rotation) et conserver la session.
    sid = decode_token(rotated.access_token)["sid"]
    before = await session_store.get(sid)
    replay = await svc.refresh(original)

    after = await session_store.get(sid)
    assert after is not None, "La session doit être conservée."
    assert before.refresh_jti == after.refresh_jti, "Pas de nouvelle rotation."
    assert decode_token(replay.refresh_token, expected_type="refresh")["jti"] == after.refresh_jti


# ─────────────────────────────────────────────────────────────────────────────
# 7 — changement de mot de passe : révoque tout sauf la session courante
# ─────────────────────────────────────────────────────────────────────────────


async def test_change_password_keeps_current_session_only(fake_redis) -> None:
    member = _FakeMember(password="Str0ngP@ssword!")
    svc = _service(member)
    req = LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!")

    # Trois sessions ouvertes depuis trois appareils.
    tokens_a = await svc.login(req, user_agent="A")
    tokens_b = await svc.login(req, user_agent="B")
    tokens_c = await svc.login(req, user_agent="C")
    sid_a = decode_token(tokens_a.access_token)["sid"]
    sid_b = decode_token(tokens_b.access_token)["sid"]
    sid_c = decode_token(tokens_c.access_token)["sid"]

    await svc.change_password(
        member,  # type: ignore[arg-type]
        ChangePasswordRequest(
            current_password="Str0ngP@ssword!",
            new_password="N3wP@ssword!",
        ),
        current_sid=sid_b,
    )

    assert await session_store.get(sid_a) is None
    assert await session_store.get(sid_b) is not None, "La session courante survit."
    assert await session_store.get(sid_c) is None


# ─────────────────────────────────────────────────────────────────────────────
# 8 — réinitialisation de mot de passe : révoque TOUTES les sessions
# ─────────────────────────────────────────────────────────────────────────────


async def test_reset_password_revokes_all_sessions(fake_redis, monkeypatch) -> None:
    member = _FakeMember(password="Str0ngP@ssword!")
    svc = _service(member)
    req = LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!")

    tokens_a = await svc.login(req, user_agent="A")
    tokens_b = await svc.login(req, user_agent="B")
    sid_a = decode_token(tokens_a.access_token)["sid"]
    sid_b = decode_token(tokens_b.access_token)["sid"]

    # On simule un reset_token valide pour notre membre.
    await cache_set(CacheKeys.password_reset_token("tok-123"), member.id, 600)

    # La méthode interroge la DB pour recharger l'objet membre : on patche
    # l'exécution de la requête SELECT pour renvoyer le même membre.
    exec_result = MagicMock()
    exec_result.scalar_one_or_none = MagicMock(return_value=member)
    svc._db.execute = AsyncMock(return_value=exec_result)

    await svc.reset_password(
        ResetPasswordRequest(
            reset_token="tok-123",
            new_password="OtherP@ssword!",
            confirm_password="OtherP@ssword!",
        )
    )

    assert await session_store.get(sid_a) is None
    assert await session_store.get(sid_b) is None
    # Le reset_token a bien été consommé.
    assert await cache_get(CacheKeys.password_reset_token("tok-123")) is None


# ─────────────────────────────────────────────────────────────────────────────
# 9 — un membre ne peut pas révoquer la session d'un autre
# ─────────────────────────────────────────────────────────────────────────────


async def test_member_cannot_revoke_other_members_session(fake_redis) -> None:
    alice = _FakeMember(member_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    bob = _FakeMember(member_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    svc_alice = _service(alice)
    svc_bob = _service(bob)

    tokens_bob = await svc_bob.login(
        LoginRequest(identifier="bob@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid_bob = decode_token(tokens_bob.access_token)["sid"]
    session_bob = await session_store.get(sid_bob)
    bob_public = session_bob.public_id

    # Alice n'a aucune session et tente la révocation avec l'id public de Bob.
    with pytest.raises(NotFoundError):
        await svc_alice.revoke_session(alice, bob_public)  # type: ignore[arg-type]

    # La session de Bob est intacte.
    assert await session_store.get(sid_bob) is not None


# ─────────────────────────────────────────────────────────────────────────────
# 10 — barrière absolue : au-delà de SESSION_ABSOLUTE_DAYS, refresh refusé
# ─────────────────────────────────────────────────────────────────────────────


async def test_refresh_fails_past_absolute_ttl(fake_redis) -> None:
    member = _FakeMember()
    svc = _service(member)
    tokens = await svc.login(
        LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!"),
        user_agent="UA",
    )
    sid = decode_token(tokens.access_token)["sid"]

    # On vieillit artificiellement la session.
    too_old = datetime.now(UTC) - timedelta(days=settings.session_absolute_days + 1)
    await fake_redis.hset(CacheKeys.session(sid), "created_at", too_old.isoformat())

    with pytest.raises(InvalidTokenError):
        await svc.refresh(tokens.refresh_token)
    # Session également révoquée.
    assert await session_store.get(sid) is None


# ─────────────────────────────────────────────────────────────────────────────
# 11 — token sans sid refusé par get_current_member
# ─────────────────────────────────────────────────────────────────────────────


async def test_access_token_without_sid_is_rejected(fake_redis) -> None:
    import jwt as _jwt

    from app.dependencies import get_current_member

    # Jeton « d'avant la migration » : pas de ``sid`` dans le payload.
    legacy = _jwt.encode(
        {
            "sub": "11111111-1111-1111-1111-111111111111",
            "type": "access",
            "iat": datetime.now(UTC),
            "exp": datetime.now(UTC) + timedelta(hours=1),
            "jti": "x",
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    db = MagicMock()
    creds = MagicMock(credentials=legacy)
    req = MagicMock()
    req.url.path = "/api/v1/members/me"
    req.state = MagicMock()

    with pytest.raises(UnauthorizedError):
        await get_current_member(request=req, credentials=creds, db=db)


# ─────────────────────────────────────────────────────────────────────────────
# 12 — update_status → révocation globale (via members/service.py)
# ─────────────────────────────────────────────────────────────────────────────


async def test_sessionstore_revoke_all_clears_index(fake_redis) -> None:
    store = SessionStore()
    s1 = await store.create(
        member_id="m-1",
        role=Role.MEMBER.value,
        user_agent="UA",
        refresh_jti="j1",
    )
    s2 = await store.create(
        member_id="m-1",
        role=Role.MEMBER.value,
        user_agent="UA",
        refresh_jti="j2",
    )
    assert await store.get(s1.sid) is not None
    assert await store.get(s2.sid) is not None

    removed = await store.revoke_all_for_member("m-1")
    assert removed == 2
    assert await store.get(s1.sid) is None
    assert await store.get(s2.sid) is None
    assert await fake_redis.smembers(CacheKeys.member_sessions("m-1")) == set()


# Sanity : asyncio.sleep(0) autorisé par la fixture asyncio.
async def test_event_loop_alive() -> None:
    await asyncio.sleep(0)
    assert True
