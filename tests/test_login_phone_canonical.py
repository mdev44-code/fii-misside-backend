"""Tests du login avec un numéro de téléphone.

On vérifie ici deux garanties ajoutées en même temps que la
canonicalisation phonenumbers :

1. ``77 123 45 67`` (forme locale, région par défaut) et
   ``+221771234567`` (forme internationale) attaquent le MÊME compteur
   de limiteur — un attaquant ne peut pas multiplier ses tentatives
   en alternant les deux formes ;
2. une forme locale se résout vers l'identifiant stocké en BDD, donc
   le flux de login retrouve le membre sans le coup du « compte
   inconnu » sur une saisie pourtant équivalente.

La BDD est mockée (``_get_by_identifier``) et Redis passe par le
``FakeRedis`` du ``conftest.py``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.auth.schemas import LoginRequest
from app.domains.auth.service import AuthService, hash_password
from app.shared.enums import MemberStatus
from app.shared.exceptions import RateLimitError, UnauthorizedError


class _FakeMember:
    def __init__(
        self,
        *,
        phone: str = "+221771234567",
        password: str = "Str0ngP@ssword!",
    ) -> None:
        self.id = "22222222-2222-2222-2222-222222222222"
        self.full_name = "Fatou"
        self.role = "member"
        self.status = MemberStatus.ACTIVE
        self.phone_number = phone
        self.password_hash = hash_password(password)


def _build_service(member: _FakeMember | None) -> AuthService:
    svc = AuthService(db=MagicMock())
    svc._get_by_identifier = AsyncMock(return_value=member)
    svc._create_tokens_for = AsyncMock(return_value=MagicMock(name="TokenResponse"))
    svc._log = AsyncMock(return_value=None)
    return svc


# ─────────────────────────────────────────────────────────────────────────────
# 1 — lookup : forme locale et forme internationale → même membre
# ─────────────────────────────────────────────────────────────────────────────


async def test_login_local_form_resolves_to_e164_member(fake_redis) -> None:
    """Une saisie '77 123 45 67' doit retrouver le membre stocké en +221…"""
    member = _FakeMember(phone="+221771234567", password="Str0ngP@ssword!")
    svc = _build_service(member=member)
    req = LoginRequest(identifier="77 123 45 67", password="Str0ngP@ssword!")

    await svc.login(req)

    # La requête BDD a reçu la forme internationale canonicalisée.
    svc._get_by_identifier.assert_awaited_once_with("+221771234567")
    svc._create_tokens_for.assert_awaited_once()


# ─────────────────────────────────────────────────────────────────────────────
# 2 — limiteur : local et international partagent le même compteur
# ─────────────────────────────────────────────────────────────────────────────


async def test_rate_limiter_shares_counter_between_local_and_international(
    fake_redis,
) -> None:
    """4 échecs en local + 1 échec en international → 429 au 5e."""
    svc = _build_service(member=None)
    req_local = LoginRequest(identifier="77 123 45 67", password="bad")
    req_intl = LoginRequest(identifier="+221771234567", password="bad")

    for _ in range(4):
        with pytest.raises(UnauthorizedError):
            await svc.login(req_local)

    # 5e tentative avec la forme internationale : si le compteur était
    # séparé, cela resterait un 401. La canonicalisation garantit la
    # même clé Redis → on obtient bien 429.
    with pytest.raises(RateLimitError) as exc_info:
        await svc.login(req_intl)
    assert exc_info.value.status_code == 429


async def test_rate_limiter_shares_counter_across_whitespace_variants(
    fake_redis,
) -> None:
    """Toutes les saisies équivalentes attaquent la même clé."""
    svc = _build_service(member=None)
    variants = [
        LoginRequest(identifier="771234567", password="bad"),
        LoginRequest(identifier="77 123 45 67", password="bad"),
        LoginRequest(identifier="77-123-45-67", password="bad"),
        LoginRequest(identifier="+221 77 123 45 67", password="bad"),
    ]
    # 4 échecs sur 4 formats différents équivalents au même numéro.
    for req in variants:
        with pytest.raises(UnauthorizedError):
            await svc.login(req)

    # 5e tentative (n'importe quelle forme) → 429.
    with pytest.raises(RateLimitError):
        await svc.login(LoginRequest(identifier="+221771234567", password="bad"))


# ─────────────────────────────────────────────────────────────────────────────
# 3 — format invalide : pas d'oracle, flux générique, compteur qui monte
# ─────────────────────────────────────────────────────────────────────────────


async def test_login_invalid_phone_falls_into_generic_flow(fake_redis) -> None:
    """Un numéro invalide (FR, trop court, lettres) → 401 générique."""
    svc = _build_service(member=None)
    for raw in ("+33612345678", "+22177", "+221abc"):
        req = LoginRequest(identifier=raw, password="bad")
        with pytest.raises(UnauthorizedError) as exc_info:
            await svc.login(req)
        assert "Identifiant ou mot de passe incorrect" in exc_info.value.message
    # La BDD n'est jamais interrogée quand l'identifiant ne peut pas être
    # canonicalisé (lookup = None) : on évite tout match improbable.
    svc._get_by_identifier.assert_not_called()


async def test_login_invalid_phone_counter_uses_cleaned_text(fake_redis) -> None:
    """Deux saisies équivalentes d'un numéro invalide se cumulent."""
    svc = _build_service(member=None)
    # Chaque saisie est équivalente à '+33 6 12 34 56 78' (invalide, région
    # non autorisée) : la forme nettoyée est identique, donc le compteur
    # est partagé. 4 + 1 → blocage.
    variants = [
        "+33 6 12 34 56 78",
        "+33.6.12.34.56.78",
        "+33-6-12-34-56-78",
        "+33612345678",
    ]
    for raw in variants:
        with pytest.raises(UnauthorizedError):
            await svc.login(LoginRequest(identifier=raw, password="bad"))
    with pytest.raises(RateLimitError):
        await svc.login(LoginRequest(identifier="+33612345678", password="bad"))


# ─────────────────────────────────────────────────────────────────────────────
# 4 — l'email garde strip().lower() (pas de régression)
# ─────────────────────────────────────────────────────────────────────────────


async def test_login_email_still_lowercased_and_stripped(fake_redis) -> None:
    svc = _build_service(member=None)
    with pytest.raises(UnauthorizedError):
        await svc.login(
            LoginRequest(identifier="  Alice@Example.COM ", password="bad")
        )
    svc._get_by_identifier.assert_awaited_once_with("alice@example.com")
