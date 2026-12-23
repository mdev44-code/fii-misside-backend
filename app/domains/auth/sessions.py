"""Stockage des sessions par appareil dans Redis.

Chaque connexion réussie ouvre une session identifiée par ``sid``
(opaque, aléatoire). Le jeton d'accès et le jeton de rafraîchissement
portent ``sid`` ; la session dans Redis sert d'index source de vérité
pour la révocation immédiate et la politique d'inactivité serveur.

Forme d'une session (clé ``session:{sid}``) :

    {
        "member_id": "<uuid>",
        "role": "<role courant au moment de la création>",
        "created_at": "<iso-utc>",
        "last_seen": "<iso-utc>",
        "user_agent": "<ua tronqué>",
        "idle_ttl_seconds": "<int>",
        "refresh_jti": "<jti courant>",
        "refresh_jti_previous": "<jti précédent, vide au départ>",
        "last_rotation_at": "<iso-utc, vide au départ>",
        "public_id": "<id court non devinable>",
    }

``member_sessions:{member_id}`` liste les sid actifs d'un membre
(ensemble Redis). On nettoie les sid orphelins à la lecture.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis.exceptions import RedisError

from app.config import settings
from app.infrastructure.cache.redis import (
    CacheKeys,
    cache_delete,
    cache_sadd,
    cache_smembers,
    cache_srem,
    get_redis,
)
from app.shared.enums import Role
from app.shared.exceptions import UnauthorizedError

# Longueur maximale du user-agent conservé en session (anti-abus et lisibilité).
_UA_MAX_LEN = 200

# Rôles « staff » soumis à la politique courte d'inactivité.
_STAFF_ROLES: frozenset[str] = frozenset(
    {Role.ADMIN.value, Role.TREASURER.value, Role.MANAGER.value}
)


@dataclass
class SessionData:
    """Vue lisible d'une session (lecture Redis décodée)."""

    sid: str
    member_id: str
    role: str
    created_at: datetime
    last_seen: datetime
    user_agent: str
    idle_ttl_seconds: int
    refresh_jti: str
    refresh_jti_previous: str
    last_rotation_at: datetime | None
    public_id: str


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _truncate_ua(user_agent: str | None) -> str:
    if not user_agent:
        return ""
    cleaned = user_agent.strip()
    return cleaned[:_UA_MAX_LEN]


def compute_idle_ttl_seconds(role: str) -> int:
    """TTL d'inactivité selon le rôle (staff court, membre simple long)."""
    if role in _STAFF_ROLES:
        return settings.session_idle_minutes_staff * 60
    return settings.session_idle_days_member * 86_400


def absolute_ttl_seconds() -> int:
    """Durée de vie absolue d'une session depuis sa création."""
    return settings.session_absolute_days * 86_400


class SessionStore:
    """Façade autour de Redis pour manipuler les sessions par appareil.

    Toutes les méthodes traitent Redis comme indisponible en remontant
    une ``UnauthorizedError`` (fail-closed) : l'authentification doit
    échouer tant que Redis est injoignable plutôt que d'ouvrir l'accès.
    """

    # ─── Création ────────────────────────────────────────────────────────
    async def create(
        self,
        *,
        member_id: str,
        role: str,
        user_agent: str | None,
        refresh_jti: str,
    ) -> SessionData:
        sid = secrets.token_urlsafe(32)
        public_id = secrets.token_urlsafe(9)
        idle_ttl = compute_idle_ttl_seconds(role)
        now = _now()
        payload: dict[str, str] = {
            "member_id": member_id,
            "role": str(role),
            "created_at": _iso(now),
            "last_seen": _iso(now),
            "user_agent": _truncate_ua(user_agent),
            "idle_ttl_seconds": str(idle_ttl),
            "refresh_jti": refresh_jti,
            "refresh_jti_previous": "",
            "last_rotation_at": "",
            "public_id": public_id,
        }
        try:
            r = get_redis()
            await r.hset(CacheKeys.session(sid), mapping=payload)
            await r.expire(CacheKeys.session(sid), idle_ttl)
            await cache_sadd(CacheKeys.member_sessions(member_id), sid)
            # Le set index n'a pas de TTL : on le nettoie à chaque lecture.
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

        return SessionData(
            sid=sid,
            member_id=member_id,
            role=str(role),
            created_at=now,
            last_seen=now,
            user_agent=payload["user_agent"],
            idle_ttl_seconds=idle_ttl,
            refresh_jti=refresh_jti,
            refresh_jti_previous="",
            last_rotation_at=None,
            public_id=public_id,
        )

    # ─── Lecture ─────────────────────────────────────────────────────────
    async def get(self, sid: str) -> SessionData | None:
        if not sid:
            return None
        try:
            raw = await get_redis().hgetall(CacheKeys.session(sid))
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc
        if not raw:
            return None
        return self._decode(sid, raw)

    async def list_for_member(self, member_id: str) -> list[SessionData]:
        """Liste les sessions actives et purge les sid expirés de l'index."""
        try:
            sids = await cache_smembers(CacheKeys.member_sessions(member_id))
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

        sessions: list[SessionData] = []
        stale: list[str] = []
        for sid in sids:
            data = await self.get(sid)
            if data is None:
                stale.append(sid)
                continue
            sessions.append(data)
        if stale:
            await cache_srem(CacheKeys.member_sessions(member_id), *stale)
        sessions.sort(key=lambda s: s.last_seen, reverse=True)
        return sessions

    # ─── Mises à jour ────────────────────────────────────────────────────
    async def touch(self, session: SessionData) -> None:
        """Marque la session active (last_seen = now) et prolonge le TTL.

        À appeler avant tout endpoint non passif.
        """
        now = _now()
        try:
            r = get_redis()
            await r.hset(CacheKeys.session(session.sid), "last_seen", _iso(now))
            await r.expire(CacheKeys.session(session.sid), session.idle_ttl_seconds)
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

    async def rotate_refresh(
        self,
        session: SessionData,
        *,
        new_jti: str,
    ) -> SessionData:
        """Rotation du refresh token : met à jour jti courant et précédent."""
        now = _now()
        previous = session.refresh_jti
        try:
            r = get_redis()
            await r.hset(
                CacheKeys.session(session.sid),
                mapping={
                    "refresh_jti": new_jti,
                    "refresh_jti_previous": previous,
                    "last_rotation_at": _iso(now),
                    "last_seen": _iso(now),
                },
            )
            await r.expire(CacheKeys.session(session.sid), session.idle_ttl_seconds)
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

        session.refresh_jti = new_jti
        session.refresh_jti_previous = previous
        session.last_rotation_at = now
        session.last_seen = now
        return session

    # ─── Révocation ──────────────────────────────────────────────────────
    async def revoke(self, sid: str, member_id: str | None = None) -> None:
        """Supprime une session et retire son sid de l'index membre."""
        if not sid:
            return
        try:
            mid = member_id
            if mid is None:
                data = await self.get(sid)
                mid = data.member_id if data else None
            await cache_delete(CacheKeys.session(sid))
            if mid:
                await cache_srem(CacheKeys.member_sessions(mid), sid)
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

    async def revoke_all_for_member(
        self,
        member_id: str,
        *,
        except_sid: str | None = None,
    ) -> int:
        """Révoque toutes les sessions d'un membre (sauf ``except_sid``)."""
        try:
            sids = await cache_smembers(CacheKeys.member_sessions(member_id))
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc

        removed = 0
        kept: list[str] = []
        for sid in sids:
            if except_sid and sid == except_sid:
                kept.append(sid)
                continue
            await cache_delete(CacheKeys.session(sid))
            removed += 1

        key = CacheKeys.member_sessions(member_id)
        try:
            await cache_delete(key)
            if kept:
                await cache_sadd(key, *kept)
        except RedisError as exc:
            raise UnauthorizedError("Service de session indisponible") from exc
        return removed

    # ─── Décodage ────────────────────────────────────────────────────────
    @staticmethod
    def _decode(sid: str, raw: dict[str, Any]) -> SessionData:
        created_at = _parse_dt(raw.get("created_at")) or _now()
        last_seen = _parse_dt(raw.get("last_seen")) or created_at
        try:
            idle_ttl = int(raw.get("idle_ttl_seconds", "0"))
        except (TypeError, ValueError):
            idle_ttl = compute_idle_ttl_seconds(str(raw.get("role", "")))
        return SessionData(
            sid=sid,
            member_id=str(raw.get("member_id", "")),
            role=str(raw.get("role", "")),
            created_at=created_at,
            last_seen=last_seen,
            user_agent=str(raw.get("user_agent", "")),
            idle_ttl_seconds=idle_ttl,
            refresh_jti=str(raw.get("refresh_jti", "")),
            refresh_jti_previous=str(raw.get("refresh_jti_previous", "")),
            last_rotation_at=_parse_dt(raw.get("last_rotation_at")),
            public_id=str(raw.get("public_id", "")),
        )


# Instance unique — pratique pour les services.
session_store = SessionStore()
