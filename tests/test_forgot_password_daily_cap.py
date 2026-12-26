"""Plafond quotidien de ``POST /auth/forgot-password``.

On vérifie :

1. Un email reçoit au plus 5 OTP sur 24 h (le compteur est partagé par
   toutes les demandes concurrentes).
2. Au-delà, la réponse reste la réponse générique (anti-énumération) et
   aucun email supplémentaire n'est envoyé.
3. Un email non associé à un compte n'avance pas le compteur — sinon un
   attaquant pourrait épuiser le quota d'une victime sans jamais voir
   son adresse réellement enregistrée.
4. Deux emails différents comptent indépendamment.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.domains.auth.schemas import ForgotPasswordRequest
from app.domains.auth.service import AuthService
from app.shared.enums import MemberStatus


class _FakeMember:
    def __init__(self, email: str = "alice@example.com") -> None:
        self.id = "11111111-1111-1111-1111-111111111111"
        self.full_name = "Alice"
        self.email = email
        self.status = MemberStatus.ACTIVE


def _build_service(member: _FakeMember | None) -> AuthService:
    svc = AuthService(db=MagicMock())
    svc._get_by_email = AsyncMock(return_value=member)
    svc._log = AsyncMock(return_value=None)
    return svc


# ─────────────────────────────────────────────────────────────────────────────
# 1 — le 6e envoi est refusé silencieusement
# ─────────────────────────────────────────────────────────────────────────────


async def test_sixth_request_is_rejected_silently(fake_redis, monkeypatch) -> None:
    svc = _build_service(_FakeMember())
    req = ForgotPasswordRequest(email="alice@example.com")

    sent: list[tuple[str, str, str]] = []

    async def fake_send(email, full_name, code):
        sent.append((email, full_name, code))

    monkeypatch.setattr(
        "app.domains.auth.service.send_password_reset_email",
        fake_send,
    )

    # Entre deux demandes, on expire le cooldown de 60 s pour simuler le
    # temps qui passe sans toucher au compteur quotidien.
    cooldown_key = "pwd_reset_cooldown:alice@example.com"

    for _ in range(5):
        fake_redis.expire_now(cooldown_key)
        await svc.request_password_reset(req)

    assert len(sent) == 5

    # 6e demande : la réponse reste la même enveloppe générique ; aucun
    # nouvel email n'est envoyé.
    fake_redis.expire_now(cooldown_key)
    result = await svc.request_password_reset(req)
    assert "expires_in_minutes" in result
    assert len(sent) == 5


# ─────────────────────────────────────────────────────────────────────────────
# 2 — un email inconnu n'avance pas le compteur d'un autre email
# ─────────────────────────────────────────────────────────────────────────────


async def test_unknown_email_does_not_consume_quota(fake_redis, monkeypatch) -> None:
    svc = _build_service(member=None)
    req = ForgotPasswordRequest(email="ghost@example.com")

    async def fake_send(email, full_name, code):  # noqa: ARG001
        raise AssertionError("ne doit pas être appelé pour un email inconnu")

    monkeypatch.setattr(
        "app.domains.auth.service.send_password_reset_email",
        fake_send,
    )

    for _ in range(10):
        await svc.request_password_reset(req)

    # Le compteur ne doit pas exister pour cet email, puisqu'on n'est
    # jamais passé par la branche d'envoi.
    daily_key = "pwd_reset_daily:ghost@example.com"
    assert await fake_redis.get(daily_key) is None


# ─────────────────────────────────────────────────────────────────────────────
# 3 — les compteurs sont scindés par email
# ─────────────────────────────────────────────────────────────────────────────


async def test_two_emails_have_independent_counters(fake_redis, monkeypatch) -> None:
    alice = _FakeMember(email="alice@example.com")
    bob = _FakeMember(email="bob@example.com")
    bob.id = "22222222-2222-2222-2222-222222222222"

    svc_alice = _build_service(alice)
    svc_bob = _build_service(bob)

    sent: list[str] = []

    async def fake_send(email, full_name, code):  # noqa: ARG001
        sent.append(email)

    monkeypatch.setattr(
        "app.domains.auth.service.send_password_reset_email",
        fake_send,
    )

    # Alice sature son quota de 5.
    cooldown_alice = "pwd_reset_cooldown:alice@example.com"
    for _ in range(5):
        fake_redis.expire_now(cooldown_alice)
        await svc_alice.request_password_reset(
            ForgotPasswordRequest(email="alice@example.com")
        )

    # Bob doit encore pouvoir recevoir son premier OTP.
    cooldown_bob = "pwd_reset_cooldown:bob@example.com"
    fake_redis.expire_now(cooldown_bob)
    await svc_bob.request_password_reset(ForgotPasswordRequest(email="bob@example.com"))

    assert sent.count("alice@example.com") == 5
    assert sent.count("bob@example.com") == 1
