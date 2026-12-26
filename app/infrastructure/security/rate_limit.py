"""Limiteur de débit par adresse IP pour les endpoints d'authentification.

Objectif : protéger ``/auth/login``, ``/auth/register``,
``/auth/register-group``, ``/auth/forgot-password``,
``/auth/verify-reset-code`` et ``/auth/reset-password`` d'un flot
automatisé envoyé depuis une IP unique, sans gêner un bureau partagé par
plusieurs membres derrière la même connexion.

Les seuils sont volontairement tolérants (voir ``RATE_LIMITS``) : on
vise la détection d'un abus clair et non du trafic humain groupé.

Résolution de l'IP cliente
──────────────────────────
Derrière un proxy (Render, Cloudflare, nginx, …), ``request.client.host``
ne vaut pas l'IP du vrai client : c'est l'IP du dernier maillon. On lit
donc un en-tête ajouté par ce maillon. Lequel ? Ça dépend de la
topologie, et choisir le mauvais ouvre un contournement trivial du
limiteur. ``CLIENT_IP_SOURCE`` (voir ``app/config.py``) rend la règle
explicite :

- ``"cf-connecting-ip"`` (défaut) : ``CF-Connecting-IP`` de Cloudflare.
  Fiable **seulement** si l'app est bien derrière Cloudflare ; sinon le
  client peut l'écrire comme il veut. Repli sur ``client.host``.
- ``"xff-last"``       : dernière valeur de ``X-Forwarded-For``. Convient
  pour une app directement derrière **un** proxy (Render en frontal) :
  la valeur ajoutée en bout de chaîne vient d'une entité qu'on contrôle.
  Les valeurs plus à gauche peuvent être écrites par le client HTTP.
- ``"xff-first"``      : première valeur de ``X-Forwarded-For``. Convient
  **uniquement** si vous maîtrisez toute la chaîne de proxys et savez
  qu'elle prépose toujours « client, proxy1, proxy2 ». Une erreur de
  topologie laisse un attaquant forger cette valeur en préfixant
  l'en-tête. À réserver aux cas où la convention est imposée par
  l'opérateur du frontal.

Repli commun : ``request.client.host``. Si tout est invalide, on
retourne ``None`` et le limiteur laisse passer (plutôt que fail-closed,
qui couperait le login sur un XFF cassé).

Journalisation diagnostic
─────────────────────────
``LOG_CLIENT_IP=true`` déclenche, à chaque appel, un ``logger.warning``
contenant uniquement ``X-Forwarded-For``, ``CF-Connecting-IP``,
``client.host`` et l'IP finalement retenue. On utilise ``warning`` et
non ``info`` parce que la configuration de logging en vigueur filtre
``INFO`` : un niveau diagnostic doit rester visible quand on l'active.
À activer pour diagnostiquer une topologie de proxy ; à laisser
désactivé en régime courant (bruit).
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging

from fastapi import Request

from app.config import settings
from app.infrastructure.cache.redis import (
    CacheKeys,
    cache_incr,
    cache_ttl,
)
from app.shared.exceptions import RateLimitError

logger = logging.getLogger(__name__)

# ── Seuils par endpoint ──────────────────────────────────────────────────────
# (max_requests, window_seconds). Pensés pour laisser un bureau associatif
# partagé (membres sur la même box fibre) opérer sans se faire bloquer :
# login/register restent tolérants, les étapes OTP sont plus serrées car
# chaque demande coûte un envoi SMTP.
RATE_LIMITS: dict[str, tuple[int, int]] = {
    "login": (30, 60),
    "register": (10, 60 * 60),
    "register-group": (10, 60 * 60),
    "forgot-password": (10, 60 * 60),
    "verify-reset-code": (20, 60 * 60),
    "reset-password": (10, 60 * 60),
}

_RATE_LIMIT_MESSAGE = "Trop de requêtes depuis votre adresse. Réessayez plus tard."


def _is_valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _first_valid(parts: list[str]) -> str | None:
    for candidate in parts:
        if _is_valid_ip(candidate):
            return candidate
    return None


def _resolve_by_source(
    *,
    source: str,
    xff: str | None,
    cf_ip: str | None,
) -> str | None:
    """Applique la stratégie ``CLIENT_IP_SOURCE`` à l'état des en-têtes.

    Retourne ``None`` si la source nominale ne produit rien d'exploitable ;
    l'appelant tente alors son repli (``client.host``).
    """
    if source == "cf-connecting-ip":
        if cf_ip and _is_valid_ip(cf_ip.strip()):
            return cf_ip.strip()
        return None

    if source in {"xff-first", "xff-last"}:
        if not xff:
            return None
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if not parts:
            return None
        if source == "xff-last":
            # On parcourt depuis la droite pour ignorer une éventuelle
            # valeur finale non parsable (rare, mais préférable à un repli
            # brutal sur client.host quand XFF contient bien une IP).
            candidate = _first_valid(list(reversed(parts)))
        else:
            candidate = _first_valid(parts)
        return candidate

    # Garde-fou : un Literal plus large qui glisse en prod → on refuse
    # plutôt que de mentir. Pydantic doit rejeter en amont, mais on garde
    # ce cas pour qu'une faute de frappe dans un override programmatique
    # se voie tout de suite.
    raise ValueError(f"CLIENT_IP_SOURCE invalide : {source!r}")


def get_client_ip(request: Request) -> str | None:
    """Retourne l'IP client selon la stratégie configurée.

    Déroulé :

    1. Applique ``CLIENT_IP_SOURCE`` (voir module docstring).
    2. Si ça ne donne rien, retombe sur ``request.client.host``.
    3. Si ``LOG_CLIENT_IP`` est actif, journalise les trois en-têtes
       d'entrée + l'IP retenue (et rien d'autre).
    """
    xff = request.headers.get("x-forwarded-for")
    cf_ip = request.headers.get("cf-connecting-ip")
    client = request.client
    host = client.host if client else None

    resolved = _resolve_by_source(
        source=settings.client_ip_source,
        xff=xff,
        cf_ip=cf_ip,
    )
    if resolved is None and host and _is_valid_ip(host):
        resolved = host

    if settings.log_client_ip:
        # On s'en tient strictement aux quatre valeurs demandées : rien
        # qui identifierait le membre, la route ou le payload. Niveau
        # ``warning`` (et non ``info``) pour que la trace reste visible
        # avec la configuration de logging actuelle, qui filtre INFO.
        logger.warning(
            "client_ip resolve: x-forwarded-for=%r cf-connecting-ip=%r client.host=%r resolved=%r",
            xff,
            cf_ip,
            host,
            resolved,
        )

    return resolved


def _hash_ip(ip: str) -> str:
    """SHA-256 — on n'écrit jamais une IP en clair dans Redis."""
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()


async def enforce_ip_rate_limit(request: Request, scope: str) -> None:
    """Incrémente le compteur IP + ``scope`` et lève 429 au-delà du seuil.

    Appelé AVANT toute logique coûteuse (DB, SMTP) d'un endpoint public.
    Un seuil absent de ``RATE_LIMITS`` lève ``KeyError`` : c'est une
    erreur de programmation, pas un chemin d'exécution attendu.
    """
    max_requests, window = RATE_LIMITS[scope]
    ip = get_client_ip(request)
    if ip is None:
        return

    key = CacheKeys.ip_rate(scope, _hash_ip(ip))
    count = await cache_incr(key, window)
    if count > max_requests:
        retry_after = await cache_ttl(key)
        if retry_after <= 0:
            retry_after = window
        raise RateLimitError(message=_RATE_LIMIT_MESSAGE, retry_after=retry_after)
