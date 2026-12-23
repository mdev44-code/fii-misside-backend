"""Tests du blocage de ``POST /auth/login`` par identifiant.

On vérifie ici la logique de rate-limiting posée dans
``AuthService.login`` (cf. app/domains/auth/service.py) :

1. 5 échecs consécutifs sur un identifiant ferment la porte pour 15
   minutes — réponse 429 avec un ``retry_after`` strictement positif ;
2. un identifiant inconnu incrémente le même compteur et déclenche le
   même blocage (pas d'oracle sur l'existence d'un compte) ;
3. une connexion réussie remet le compteur à zéro pour cet identifiant ;
4. le verrou survit aux appels suivants : tant que la clé Redis du
   blocage existe, chaque tentative renvoie un 429 ;
5. les compteurs de deux identifiants différents sont indépendants.

La couche DB est mockée (``_get_by_identifier``) et la couche Redis
passe par le ``FakeRedis`` installé via la fixture ``fake_redis``
(cf. conftest.py). ``_create_tokens_for`` et ``_log`` sont remplacés
par des AsyncMock pour isoler la logique de rate-limit de la
génération JWT et de l'audit.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.auth.schemas import LoginRequest
from app.domains.auth.service import AuthService, hash_password
from app.shared.enums import MemberStatus
from app.shared.exceptions import RateLimitError, UnauthorizedError


class _FakeMember:
    """Membre juste assez complet pour satisfaire AuthService.login."""

    def __init__(
        self,
        *,
        member_id: str = "11111111-1111-1111-1111-111111111111",
        password: str = "Str0ngP@ssword!",
        status: str = MemberStatus.ACTIVE,
        full_name: str = "Alice",
        role: str = "member",
    ) -> None:
        self.id = member_id
        self.full_name = full_name
        self.role = role
        self.status = status
        self.password_hash = hash_password(password)


def _build_service(member: _FakeMember | None) -> AuthService:
    """Fabrique un AuthService avec les dépendances externes mockées."""
    svc = AuthService(db=MagicMock())
    svc._get_by_identifier = AsyncMock(return_value=member)
    # On évite d'exercer la couche JWT et les audit logs ici : ces parties
    # sont testées ailleurs (ou le seront), et elles ne participent pas à
    # la logique de blocage étudiée dans ce fichier.
    svc._create_tokens_for = AsyncMock(return_value=MagicMock(name="TokenResponse"))
    svc._log = AsyncMock(return_value=None)
    return svc


# ─────────────────────────────────────────────────────────────────────────────
# 1 & 2 — identifiant inconnu : blocage au 5e échec, message générique
# ─────────────────────────────────────────────────────────────────────────────


async def test_unknown_identifier_locks_after_five_failures(fake_redis) -> None:
    svc = _build_service(member=None)
    req = LoginRequest(identifier="ghost@example.com", password="whatever")

    # Les 4 premiers échecs restent 401 — pas encore de verrou.
    for _ in range(4):
        with pytest.raises(UnauthorizedError) as exc_info:
            await svc.login(req)
        assert exc_info.value.status_code == 401
        assert "Identifiant ou mot de passe incorrect" in exc_info.value.message

    # Le 5e échec ferme la porte avec un 429 et un Retry-After > 0.
    with pytest.raises(RateLimitError) as exc_info:
        await svc.login(req)
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after > 0
    assert exc_info.value.retry_after <= 15 * 60
    # Message générique : pas d'oracle sur l'existence du compte.
    assert "tentatives" in exc_info.value.message.lower()


async def test_blocked_identifier_stays_blocked_on_next_try(fake_redis) -> None:
    svc = _build_service(member=None)
    req = LoginRequest(identifier="ghost@example.com", password="whatever")

    for _ in range(5):
        with pytest.raises((UnauthorizedError, RateLimitError)):
            await svc.login(req)

    # La 6e tentative doit encore être bloquée, sans incrémenter le compteur
    # (c'est la clé de blocage qui parle maintenant).
    with pytest.raises(RateLimitError) as exc_info:
        await svc.login(req)
    assert exc_info.value.status_code == 429
    # La DB ne doit même plus être interrogée tant que le verrou est actif.
    assert svc._get_by_identifier.await_count == 5


# ─────────────────────────────────────────────────────────────────────────────
# 3 — connexion réussie : remise à zéro du compteur
# ─────────────────────────────────────────────────────────────────────────────


async def test_successful_login_resets_counter(fake_redis) -> None:
    member = _FakeMember(password="Str0ngP@ssword!")
    svc = _build_service(member=member)

    bad = LoginRequest(identifier="alice@example.com", password="wrong-password")
    good = LoginRequest(identifier="alice@example.com", password="Str0ngP@ssword!")

    # 4 échecs : juste sous le seuil.
    for _ in range(4):
        with pytest.raises(UnauthorizedError):
            await svc.login(bad)

    # Connexion réussie → compteur reset, aucune exception.
    await svc.login(good)

    # On peut à nouveau échouer 4 fois sans que le verrou se déclenche.
    for _ in range(4):
        with pytest.raises(UnauthorizedError):
            await svc.login(bad)

    # Et c'est bien au 5e échec de la nouvelle série que le verrou se pose.
    with pytest.raises(RateLimitError):
        await svc.login(bad)


# ─────────────────────────────────────────────────────────────────────────────
# 4 — compte existant mais non actif : la réponse dépend du mot de passe
# ─────────────────────────────────────────────────────────────────────────────


async def test_inactive_account_wrong_password_looks_generic(fake_redis) -> None:
    """Un mot de passe erroné renvoie le message générique quel que soit le statut.

    Un attaquant ne doit rien apprendre tant qu'il n'a pas trouvé le mot de
    passe : la réponse pour un compte suspendu avec mauvais mot de passe est
    la même que pour un identifiant inconnu, et le compteur s'incrémente.
    """
    member = _FakeMember(
        password="Str0ngP@ssword!",
        status=MemberStatus.SUSPENDED,
    )
    svc = _build_service(member=member)
    req_bad = LoginRequest(identifier="suspended@example.com", password="wrong-password")

    with pytest.raises(UnauthorizedError) as exc_info:
        await svc.login(req_bad)
    assert "Identifiant ou mot de passe incorrect" in exc_info.value.message

    # Le compteur monte normalement : 3 échecs de plus puis blocage au 5e.
    for _ in range(3):
        with pytest.raises(UnauthorizedError):
            await svc.login(req_bad)
    with pytest.raises(RateLimitError):
        await svc.login(req_bad)

    # Aucune session n'a été ouverte.
    svc._create_tokens_for.assert_not_called()


async def test_inactive_account_correct_password_shows_status(fake_redis) -> None:
    """Avec le bon mot de passe, un compte non actif voit un message explicite.

    Le compteur n'est ni incrémenté (ce n'est pas un échec d'authentification)
    ni remis à zéro (sinon un attaquant qui connaît un mot de passe fuité
    pourrait blanchir un verrou monté sur le même identifiant).
    Aucune session n'est créée.
    """
    member = _FakeMember(
        password="Str0ngP@ssword!",
        status=MemberStatus.SUSPENDED,
    )
    svc = _build_service(member=member)
    req_bad = LoginRequest(identifier="suspended@example.com", password="wrong-password")
    req_good = LoginRequest(identifier="suspended@example.com", password="Str0ngP@ssword!")

    # On monte le compteur à 3 avec des mauvais mots de passe.
    for _ in range(3):
        with pytest.raises(UnauthorizedError):
            await svc.login(req_bad)

    # Bon mot de passe + statut non actif → message explicite, pas 429.
    with pytest.raises(UnauthorizedError) as exc_info:
        await svc.login(req_good)
    assert exc_info.value.status_code == 401
    assert (
        "inactif" in exc_info.value.message.lower() or "suspendu" in exc_info.value.message.lower()
    )

    # Pas de session, pas d'audit log de LOGIN.
    svc._create_tokens_for.assert_not_called()
    svc._log.assert_not_called()

    # Compteur inchangé : il reste à 3. Deux nouveaux mauvais mots de passe
    # déclenchent donc le blocage au 5e (3 + 2 = 5), pas au 7e.
    with pytest.raises(UnauthorizedError):
        await svc.login(req_bad)
    with pytest.raises(RateLimitError):
        await svc.login(req_bad)


async def test_inactive_account_correct_password_does_not_reset_counter(fake_redis) -> None:
    """Deuxième face du même garde-fou : pas de reset non plus.

    4 mauvais mots de passe + 1 bon sur compte suspendu doivent laisser le
    compteur à 4 : le 5e mauvais mot de passe suivant déclenche le blocage.
    """
    member = _FakeMember(
        password="Str0ngP@ssword!",
        status=MemberStatus.INACTIVE,
    )
    svc = _build_service(member=member)
    req_bad = LoginRequest(identifier="inactive@example.com", password="wrong-password")
    req_good = LoginRequest(identifier="inactive@example.com", password="Str0ngP@ssword!")

    for _ in range(4):
        with pytest.raises(UnauthorizedError):
            await svc.login(req_bad)

    with pytest.raises(UnauthorizedError) as exc_info:
        await svc.login(req_good)
    assert (
        "inactif" in exc_info.value.message.lower() or "suspendu" in exc_info.value.message.lower()
    )

    # Compteur toujours à 4 → le prochain échec est le 5e et verrouille.
    with pytest.raises(RateLimitError):
        await svc.login(req_bad)


# ─────────────────────────────────────────────────────────────────────────────
# 5 — isolation entre identifiants
# ─────────────────────────────────────────────────────────────────────────────


async def test_lock_is_scoped_per_identifier(fake_redis) -> None:
    svc = _build_service(member=None)
    req_a = LoginRequest(identifier="alice@example.com", password="x")
    req_b = LoginRequest(identifier="bob@example.com", password="x")

    # On verrouille Alice.
    for _ in range(5):
        with pytest.raises((UnauthorizedError, RateLimitError)):
            await svc.login(req_a)

    # Bob doit toujours pouvoir tenter : premier échec = 401, pas 429.
    with pytest.raises(UnauthorizedError):
        await svc.login(req_b)


# ─────────────────────────────────────────────────────────────────────────────
# 6 — normalisation : les variantes de casse convergent vers la même clé
# ─────────────────────────────────────────────────────────────────────────────


async def test_identifier_normalization_shares_counter(fake_redis) -> None:
    """``Alice@Example.COM`` et ``alice@example.com`` partagent le compteur."""
    svc = _build_service(member=None)
    req_mixed = LoginRequest(identifier="  Alice@Example.COM ", password="x")
    req_lower = LoginRequest(identifier="alice@example.com", password="x")

    # 4 échecs avec la variante en casse mixte…
    for _ in range(4):
        with pytest.raises(UnauthorizedError):
            await svc.login(req_mixed)

    # …puis 1 échec avec la variante normalisée doit déclencher le blocage.
    with pytest.raises(RateLimitError):
        await svc.login(req_lower)
