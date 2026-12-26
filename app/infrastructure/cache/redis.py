import redis.asyncio as aioredis

from app.config import settings

# Variable globale : le client Redis partagé dans toute l'application
_redis_client: aioredis.Redis | None = None


async def init_redis() -> None:
    """
    Initialise la connexion Redis au démarrage de l'application.
    Appelé une seule fois dans le lifespan de main.py.
    """
    global _redis_client
    _redis_client = aioredis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,  # retourne des str Python, pas des bytes
    )
    # ping() vérifie que Redis est bien accessible
    await _redis_client.ping()
    print("✅ Redis connecté")


async def close_redis() -> None:
    """Ferme proprement la connexion à l'arrêt de l'application."""
    global _redis_client
    if _redis_client:
        await _redis_client.aclose()
        print("Redis déconnecté")


def get_redis() -> aioredis.Redis:
    """
    Retourne le client Redis initialisé.
    Lève une erreur si init_redis() n'a pas encore été appelé.
    """
    if not _redis_client:
        raise RuntimeError("Redis non initialisé. init_redis() doit être appelé au démarrage.")
    return _redis_client


# ── Helpers génériques ────────────────────────────────────────────────────────
# Ces fonctions wrappent les opérations Redis de base pour un usage plus simple.


async def cache_set(key: str, value: str, ttl_seconds: int) -> None:
    """
    Stocke une valeur avec une durée de vie.
    setex = SET + EXpire : stocke ET définit l'expiration en une seule commande.

    Exemple :
        await cache_set("invitation:abc123", "member-uuid", 72 * 3600)
        # La clé sera automatiquement supprimée après 72 heures
    """
    await get_redis().setex(key, ttl_seconds, value)


async def cache_get(key: str) -> str | None:
    """
    Récupère une valeur par sa clé.
    Retourne None si la clé n'existe pas ou a expiré.
    """
    return await get_redis().get(key)


async def cache_delete(key: str) -> None:
    """Supprime une clé (ex: lors d'un logout, on supprime le refresh token)."""
    await get_redis().delete(key)


async def cache_exists(key: str) -> bool:
    """Vérifie si une clé existe encore (pas expirée)."""
    return bool(await get_redis().exists(key))


async def cache_incr(key: str, ttl_seconds: int) -> int:
    """
    Incrémente un compteur atomiquement et pose le TTL au 1er appel.
    Utilisé pour limiter les tentatives sur un code OTP.
    """
    r = get_redis()
    value = await r.incr(key)
    if value == 1:
        await r.expire(key, ttl_seconds)
    return value


async def cache_ttl(key: str) -> int:
    """
    Retourne le TTL restant d'une clé, en secondes.
    -2 si la clé n'existe pas, -1 si elle n'expire jamais.
    """
    return int(await get_redis().ttl(key))


async def cache_expire(key: str, ttl_seconds: int) -> bool:
    """Prolonge (ou réduit) le TTL d'une clé existante."""
    return bool(await get_redis().expire(key, ttl_seconds))


async def cache_sadd(key: str, *members: str) -> int:
    """Ajoute un ou plusieurs membres à un Set Redis."""
    if not members:
        return 0
    return int(await get_redis().sadd(key, *members))


async def cache_srem(key: str, *members: str) -> int:
    """Retire un ou plusieurs membres d'un Set Redis."""
    if not members:
        return 0
    return int(await get_redis().srem(key, *members))


async def cache_smembers(key: str) -> set[str]:
    """Retourne l'ensemble des membres du Set (vide si clé absente)."""
    members = await get_redis().smembers(key)
    return set(members) if members else set()


# ── Clés standardisées ────────────────────────────────────────────────────────
# CacheKeys centralise la construction des clés Redis.
# Avantage : pas de typo dispersées dans le code, tout est ici.
# Ex : CacheKeys.session(sid), CacheKeys.invitation_token(token).


class CacheKeys:
    """Fabrique de clés Redis — nommage cohérent et centralisé."""

    @staticmethod
    def session(sid: str) -> str:
        """
        Clé d'une session par appareil.
        Contient member_id, created_at, last_seen, user_agent tronqué,
        idle_ttl_seconds, jti courant / précédent, date de rotation.
        """
        return f"session:{sid}"

    @staticmethod
    def member_sessions(member_id: str) -> str:
        """
        Set Redis listant les sid d'un membre, pour révocation groupée
        et pour l'endpoint GET /auth/sessions.
        """
        return f"member_sessions:{member_id}"

    @staticmethod
    def invitation_token(token: str) -> str:
        return f"invitation:{token}"

    @staticmethod
    def group_invite_token(token: str) -> str:
        return f"group_invite:{token}"

    @staticmethod
    def login_attempts(identifier_hash: str) -> str:
        """
        Compteur d'échecs de login pour un identifiant.
        ``identifier_hash`` : sha256(identifiant normalisé) — on ne stocke
        jamais l'identifiant en clair dans Redis.
        """
        return f"login_attempts:{identifier_hash}"

    @staticmethod
    def login_block(identifier_hash: str) -> str:
        """Verrou de 15 min sur un identifiant après trop d'échecs."""
        return f"login_block:{identifier_hash}"

    @staticmethod
    def password_reset_code(email: str) -> str:
        """Code OTP indexé par email. Ex: 'pwd_reset_code:a@b.com'"""
        return f"pwd_reset_code:{email}"

    @staticmethod
    def password_reset_attempts(email: str) -> str:
        """Compteur de tentatives. Ex: 'pwd_reset_attempts:a@b.com'"""
        return f"pwd_reset_attempts:{email}"

    @staticmethod
    def password_reset_token(token: str) -> str:
        """Token à usage unique post-vérification. Ex: 'pwd_reset_token:xyz'"""
        return f"pwd_reset_token:{token}"

    @staticmethod
    def password_reset_cooldown(email: str) -> str:
        """Anti-spam entre deux demandes. Ex: 'pwd_reset_cooldown:a@b.com'"""
        return f"pwd_reset_cooldown:{email}"

    @staticmethod
    def password_reset_daily(email: str) -> str:
        """Compteur d'envois d'OTP sur 24 h pour un email."""
        return f"pwd_reset_daily:{email}"

    @staticmethod
    def ip_rate(scope: str, ip_hash: str) -> str:
        """Compteur de requêtes par IP pour un endpoint sensible.

        ``scope`` nomme l'endpoint (``login``, ``register``, ...). On hash
        l'IP pour ne jamais stocker d'identifiant réseau en clair.
        """
        return f"ip_rate:{scope}:{ip_hash}"
