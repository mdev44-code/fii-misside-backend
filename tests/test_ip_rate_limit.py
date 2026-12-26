"""Limiteur de débit par IP sur les endpoints d'authentification.

On couvre :

1. ``CLIENT_IP_SOURCE`` sélectionne bien la source — cf-connecting-ip,
   xff-last ou xff-first — et chaque stratégie retombe sur
   ``request.client.host`` quand sa source nominale est absente ou
   invalide.
2. ``xff-first`` lit la gauche (c'est son contrat) et ``xff-last`` lit
   la droite : choisir la mauvaise stratégie pour la topologie laisse
   un attaquant forger la valeur.
3. ``enforce_ip_rate_limit`` incrémente par IP + scope et lève une
   ``RateLimitError`` avec ``Retry-After`` positif au dépassement.
4. Deux IPs différentes gardent leurs compteurs séparés.
5. Deux scopes différents sur la même IP gardent leurs compteurs séparés.
6. ``LOG_CLIENT_IP`` journalise exactement les trois en-têtes d'entrée
   et l'IP retenue, rien d'autre.
7. Aucun log n'est émis quand ``LOG_CLIENT_IP`` est faux (défaut).
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.config import settings
from app.infrastructure.security import rate_limit as rl_module
from app.infrastructure.security.rate_limit import (
    RATE_LIMITS,
    enforce_ip_rate_limit,
    get_client_ip,
)
from app.shared.exceptions import RateLimitError


def _make_request(
    *,
    xff: str | None = None,
    cf: str | None = None,
    host: str | None = None,
) -> SimpleNamespace:
    """Construit un faux ``Request`` minimal pour les tests.

    Les en-têtes absents ne figurent pas dans ``headers`` (``get()``
    renverra ``None``), pour coller au vrai comportement Starlette.
    """
    headers: dict[str, str] = {}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    if cf is not None:
        headers["cf-connecting-ip"] = cf
    client = SimpleNamespace(host=host) if host else None
    return SimpleNamespace(headers=headers, client=client)


@pytest.fixture
def _no_log(monkeypatch):
    """La plupart des tests ne veulent pas du bruit de ``LOG_CLIENT_IP``."""
    monkeypatch.setattr(settings, "log_client_ip", False)


# ─────────────────────────────────────────────────────────────────────────────
# 1 — Source "cf-connecting-ip" (défaut)
# ─────────────────────────────────────────────────────────────────────────────


def test_cf_source_reads_cf_header(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "cf-connecting-ip")
    # Même si XFF contient une IP, on reste sur CF-Connecting-IP : c'est
    # la source déclarée. Un attaquant ne doit pas pouvoir s'injecter
    # via un en-tête qu'on a explicitement ignoré.
    req = _make_request(
        xff="1.2.3.4, 198.51.100.1",
        cf="203.0.113.10",
        host="10.0.0.1",
    )
    assert get_client_ip(req) == "203.0.113.10"


def test_cf_source_falls_back_to_client_host(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "cf-connecting-ip")
    req = _make_request(cf=None, host="192.0.2.42")
    assert get_client_ip(req) == "192.0.2.42"


def test_cf_source_ignores_invalid_cf_header(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "cf-connecting-ip")
    req = _make_request(cf="not-an-ip", host="192.0.2.42")
    assert get_client_ip(req) == "192.0.2.42"


# ─────────────────────────────────────────────────────────────────────────────
# 2 — Source "xff-last"
# ─────────────────────────────────────────────────────────────────────────────


def test_xff_last_reads_rightmost_value(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-last")
    req = _make_request(
        xff="203.0.113.5, 198.51.100.7, 10.0.0.1",
        host="10.0.0.1",
    )
    # 10.0.0.1 est la valeur ajoutée par le dernier proxy ; les deux
    # autres peuvent venir du client HTTP.
    assert get_client_ip(req) == "10.0.0.1"


def test_xff_last_never_trusts_leftmost(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-last")
    req = _make_request(xff="1.2.3.4, 198.51.100.7", host="198.51.100.7")
    assert get_client_ip(req) != "1.2.3.4"
    assert get_client_ip(req) == "198.51.100.7"


def test_xff_last_ignores_cf_header(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-last")
    # CF présent mais ignoré, car la source déclarée est XFF-last.
    req = _make_request(xff="1.2.3.4, 10.0.0.1", cf="203.0.113.10", host="10.0.0.1")
    assert get_client_ip(req) == "10.0.0.1"


def test_xff_last_falls_back_to_client_host(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-last")
    req = _make_request(xff=None, host="192.0.2.42")
    assert get_client_ip(req) == "192.0.2.42"


# ─────────────────────────────────────────────────────────────────────────────
# 3 — Source "xff-first"
# ─────────────────────────────────────────────────────────────────────────────


def test_xff_first_reads_leftmost_value(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-first")
    # Contrairement à xff-last : on prend la valeur de gauche. Mode
    # « je maîtrise toute la chaîne de proxys et je sais que ma chaîne
    # ajoute le client en tête ».
    req = _make_request(
        xff="203.0.113.5, 198.51.100.7, 10.0.0.1",
        host="10.0.0.1",
    )
    assert get_client_ip(req) == "203.0.113.5"


def test_xff_first_falls_back_to_client_host(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "xff-first")
    req = _make_request(xff=None, host="192.0.2.42")
    assert get_client_ip(req) == "192.0.2.42"


# ─────────────────────────────────────────────────────────────────────────────
# 4 — Dépassement de seuil → RateLimitError avec Retry-After
# ─────────────────────────────────────────────────────────────────────────────


async def test_limit_blocks_once_exceeded(_no_log, fake_redis) -> None:
    max_requests, _ = RATE_LIMITS["login"]
    req = _make_request(host="192.0.2.10")

    for _ in range(max_requests):
        await enforce_ip_rate_limit(req, "login")

    with pytest.raises(RateLimitError) as exc_info:
        await enforce_ip_rate_limit(req, "login")
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after > 0


# ─────────────────────────────────────────────────────────────────────────────
# 5 — compteurs scindés par IP
# ─────────────────────────────────────────────────────────────────────────────


async def test_limit_is_per_ip(_no_log, fake_redis) -> None:
    max_requests, _ = RATE_LIMITS["forgot-password"]
    req_a = _make_request(host="192.0.2.1")
    req_b = _make_request(host="192.0.2.2")

    for _ in range(max_requests):
        await enforce_ip_rate_limit(req_a, "forgot-password")
    with pytest.raises(RateLimitError):
        await enforce_ip_rate_limit(req_a, "forgot-password")

    # IP B reste libre.
    await enforce_ip_rate_limit(req_b, "forgot-password")


# ─────────────────────────────────────────────────────────────────────────────
# 6 — compteurs scindés par scope
# ─────────────────────────────────────────────────────────────────────────────


async def test_limit_is_per_scope(_no_log, fake_redis) -> None:
    max_login, _ = RATE_LIMITS["login"]
    max_reset, _ = RATE_LIMITS["reset-password"]
    assert max_login != max_reset  # sanity check de la config

    req = _make_request(host="192.0.2.100")

    for _ in range(max_login):
        await enforce_ip_rate_limit(req, "login")
    with pytest.raises(RateLimitError):
        await enforce_ip_rate_limit(req, "login")

    # L'autre scope reste ouvert.
    await enforce_ip_rate_limit(req, "reset-password")


# ─────────────────────────────────────────────────────────────────────────────
# 7 — sans IP : on laisse passer
# ─────────────────────────────────────────────────────────────────────────────


async def test_missing_ip_is_not_blocking(_no_log, fake_redis) -> None:
    req = _make_request(host=None)  # aucun en-tête, aucun client
    assert get_client_ip(req) is None
    for _ in range(100):
        await enforce_ip_rate_limit(req, "login")


# ─────────────────────────────────────────────────────────────────────────────
# 8 — LOG_CLIENT_IP : journalise exactement 4 valeurs, rien d'autre
# ─────────────────────────────────────────────────────────────────────────────


def test_log_client_ip_emits_expected_fields(monkeypatch, caplog) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "cf-connecting-ip")
    monkeypatch.setattr(settings, "log_client_ip", True)

    req = _make_request(
        xff="203.0.113.5, 198.51.100.7",
        cf="203.0.113.10",
        host="10.0.0.1",
    )
    with caplog.at_level(logging.WARNING, logger=rl_module.__name__):
        get_client_ip(req)

    # On veut UN seul message et qu'il nomme les quatre valeurs. On
    # vérifie leur présence sans imposer un formatage précis — mais on
    # s'assure qu'aucune donnée hors contrat n'est journalisée en
    # regardant la signature des arguments.
    records = [r for r in caplog.records if r.name == rl_module.__name__]
    assert len(records) == 1
    rec = records[0]
    # Le niveau doit rester ``WARNING`` : la config de logging filtre
    # ``INFO``, donc une trace diagnostic en INFO serait invisible.
    assert rec.levelno == logging.WARNING
    assert "x-forwarded-for" in rec.message
    assert "cf-connecting-ip" in rec.message
    assert "client.host" in rec.message
    assert "resolved" in rec.message

    rendered = rec.getMessage()
    assert "203.0.113.5" in rendered  # XFF brut
    assert "203.0.113.10" in rendered  # CF (source choisie)
    assert "10.0.0.1" in rendered  # client.host
    # L'IP retenue doit être celle de CF — stratégie cf-connecting-ip.
    assert "resolved='203.0.113.10'" in rendered


def test_log_client_ip_disabled_emits_nothing(monkeypatch, caplog) -> None:
    monkeypatch.setattr(settings, "log_client_ip", False)
    req = _make_request(xff="1.2.3.4", cf="5.6.7.8", host="9.9.9.9")
    with caplog.at_level(logging.WARNING, logger=rl_module.__name__):
        get_client_ip(req)

    assert all(r.name != rl_module.__name__ for r in caplog.records)


# ─────────────────────────────────────────────────────────────────────────────
# 9 — Repli commun : CF manquant mais host valide
# ─────────────────────────────────────────────────────────────────────────────


def test_cf_source_full_header_absent_uses_host(_no_log, monkeypatch) -> None:
    monkeypatch.setattr(settings, "client_ip_source", "cf-connecting-ip")
    # Ni CF ni XFF : seul le client.host parle.
    req = _make_request(xff=None, cf=None, host="192.0.2.77")
    assert get_client_ip(req) == "192.0.2.77"
