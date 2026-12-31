"""
config.py — Configuration centralisée de l'application.

Pydantic-settings lit automatiquement le fichier .env et valide
chaque valeur selon son type Python. Si une variable obligatoire
est manquante, l'application refuse de démarrer avec un message clair.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Valeurs placeholder refusées pour JWT_SECRET_KEY en production.
# Comparaison insensible à la casse (cf. _check_production_jwt_secret).
_JWT_SECRET_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "changeme",
        "change-me",
        "secret",
        "password",
        "placeholder",
        "example",
        "test",
        "default",
    }
)
_JWT_SECRET_MIN_PROD = 32
_JWT_SECRET_MIN_OTHER = 16


class Settings(BaseSettings):
    """
    Toutes les variables de configuration de l'application.

    BaseSettings de pydantic-settings lit automatiquement le .env
    et convertit les valeurs dans le bon type Python.
    Ex : DEBUG="true" dans .env → self.debug = True (bool) en Python.
    """

    # On indique à Pydantic où trouver le fichier .env
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,  # DATABASE_URL = database_url, peu importe la casse
        extra="ignore",  # ignore les variables inconnues dans .env
    )

    # ── Application ───────────────────────────────────────────────────────────
    app_name: str = "Fii-Misside"
    app_version: str = "1.0.0"
    # Literal["a", "b"] signifie : seules ces valeurs sont acceptées
    environment: Literal["development", "staging", "production", "test"] = "development"
    debug: bool = False
    frontend_url: str = "http://localhost:4200"

    # ── API ───────────────────────────────────────────────────────────────────
    api_prefix: str = "/api/v1"
    # Stocké comme string dans .env, on le convertit en liste dans la property
    allowed_origins: str = "http://localhost:4200"

    # ── Base de données ───────────────────────────────────────────────────────
    database_url: str
    database_url_sync: str

    # ── Redis ─────────────────────────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379/0"

    # ── JWT ───────────────────────────────────────────────────────────────────
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 30

    # ── Sessions (par appareil) ───────────────────────────────────────────────
    # Inactivité serveur : chaque requête authentifiée prolonge le TTL de la
    # session Redis sauf pour les endpoints « passifs » listés ci-dessous.
    # Durée absolue : barrière supplémentaire depuis la création de la session.
    session_idle_minutes_staff: int = 30
    session_idle_days_member: int = 7
    session_absolute_days: int = 30
    # Chemins d'endpoints (full path, préfixe API inclus) qui NE prolongent pas
    # le TTL de la session. CSV sans espace.
    session_passive_paths: str = "/api/v1/notifications/count"

    # ── Invitations ───────────────────────────────────────────────────────────
    invitation_token_expire_hours: int = 72

    # ── Cotisations ───────────────────────────────────────────────────────────
    contribution_mode: Literal["free", "fixed"] = "free"
    contribution_fixed_amount: int = 5000
    # Jours du mois où le scheduler envoie le rappel (Africa/Dakar).
    # Valeur par défaut : le 1er et le 10 du mois.
    contribution_reminder_days: list[int] = [1, 10]
    contribution_reminder_hour: int = 9

    # ── Scheduler ─────────────────────────────────────────────────────────────
    # Active le démarrage d'APScheduler dans le lifespan. Mettre à false en
    # test ou sur une instance secondaire pour couper les jobs automatiques.
    enable_scheduler: bool = True

    # ── AWS S3 ────────────────────────────────────────────────────────────────────
    aws_access_key_id: str = Field(default="", env="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str = Field(default="", env="AWS_SECRET_ACCESS_KEY")
    aws_s3_bucket_name: str = Field(default="", env="AWS_S3_BUCKET_NAME")
    aws_s3_region: str = Field(default="auto", env="AWS_S3_REGION")
    aws_s3_endpoint_url: str | None = Field(default=None, env="AWS_S3_ENDPOINT_URL")
    aws_s3_public_url: str | None = Field(default=None, env="AWS_S3_PUBLIC_URL")

    # ── Email (SMTP) ──────────────────────────────────────────────────────────
    smtp_host: str = Field(default="", env="SMTP_HOST")
    smtp_port: int = Field(default=587, env="SMTP_PORT")
    smtp_user: str = Field(default="", env="SMTP_USER")
    smtp_password: str = Field(default="", env="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="", env="SMTP_FROM_EMAIL")
    smtp_from_name: str = Field(default="Fii Misside", env="SMTP_FROM_NAME")
    smtp_use_tls: bool = Field(default=True, env="SMTP_USE_TLS")

    # ── Notifications Web Push (VAPID) ─────────────────────────────────────────
    # Clés VAPID générées hors de l'application (ex : `vapid --gen` ou le script
    # `web-push generate-vapid-keys`). Laisser vide pour désactiver le push —
    # le canal reste inerte, aucune route n'échoue mais aucun envoi n'est tenté.
    # La clé privée n'est jamais journalisée, les endpoints non plus (cf.
    # ``app/domains/notifications/push/service.py``).
    # VAPID_PUBLIC_KEY : clé publique base64url (format uncompressed P-256 65B)
    # VAPID_PRIVATE_KEY : clé privée base64url
    # VAPID_SUBJECT    : mailto: ou URL d'identification de l'émetteur ; requis
    #                     par les services push (FCM, Mozilla, Apple, WNS).
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = ""

    # ── Admin initial ─────────────────────────────────────────────────────────
    first_admin_phone: str = ""
    first_admin_email: str = ""
    first_admin_password: str = ""

    # ── Résolution de l'IP cliente ────────────────────────────────────────────
    # Source de vérité pour l'IP cliente derrière un ou plusieurs proxys.
    # Valeurs :
    #   - "cf-connecting-ip" : lire CF-Connecting-IP (défaut). Fiable UNIQUEMENT
    #                          si l'application est effectivement derrière
    #                          Cloudflare — sinon un client peut forger l'en-tête.
    #   - "xff-last"         : dernière IP de X-Forwarded-For. À choisir derrière
    #                          un proxy à un saut (Render direct) : la valeur
    #                          ajoutée par le dernier proxy est la seule fiable.
    #   - "xff-first"        : première IP de X-Forwarded-For. À choisir si vous
    #                          contrôlez toute la chaîne de proxys ET qu'elle
    #                          écrit toujours « client, proxy1, proxy2 ». Une
    #                          mauvaise topologie laisse un attaquant falsifier
    #                          cette valeur.
    # Repli commun : ``request.client.host``.
    client_ip_source: Literal["cf-connecting-ip", "xff-last", "xff-first"] = "cf-connecting-ip"
    # Journalise, pour chaque appel au limiteur, les en-têtes X-Forwarded-For,
    # CF-Connecting-IP, request.client.host, ainsi que l'IP finalement retenue.
    # À activer pour diagnostiquer une topologie de proxy ou un faux positif
    # de 429 ; à laisser à ``false`` en régime courant (bruit dans les logs).
    log_client_ip: bool = False

    # ── Numéros de téléphone ──────────────────────────────────────────────────
    # Régions ISO-3166 alpha-2 acceptées pour les numéros stockés (CSV sans
    # espace). La canonicalisation (cf. app/shared/phone.py) rejette tout
    # numéro dont la région n'est pas dans cette liste.
    phone_allowed_regions: str = "SN,GN"
    # Région appliquée quand l'identifiant du login est un numéro local (sans
    # indicatif +221 / +224). Les écritures (inscription, profil, seed) ne
    # tombent JAMAIS sur ce défaut : elles exigent un numéro international.
    # Doit faire partie de PHONE_ALLOWED_REGIONS, sinon le démarrage échoue.
    phone_default_region: str = "SN"

    # ── Validators ───────────────────────────────────────────────────────────
    @field_validator("jwt_secret_key")
    @classmethod
    def secret_key_must_be_strong(cls, v: str) -> str:
        """
        Plancher valable hors production (dev, staging, test, CI).
        La règle de production (≥ 32 caractères, pas une valeur
        placeholder) est appliquée par _check_production_jwt_secret.
        """
        if len(v) < _JWT_SECRET_MIN_OTHER:
            raise ValueError(
                f"JWT_SECRET_KEY doit faire au moins {_JWT_SECRET_MIN_OTHER} caractères"
            )
        return v

    @model_validator(mode="after")
    def _check_phone_regions(self) -> "Settings":
        """La région par défaut doit faire partie des régions autorisées.

        Sans cette garde, un numéro local au login passerait par une région
        que les écritures n'acceptent pas : les clés de limiteur et les
        lookups BDD cesseraient d'être cohérents entre login et inscription.
        Les codes ISO sont normalisés en majuscules (``sn`` → ``SN``).
        """
        allowed = {
            code.strip().upper() for code in self.phone_allowed_regions.split(",") if code.strip()
        }
        if not allowed:
            raise ValueError(
                "PHONE_ALLOWED_REGIONS doit contenir au moins un code région "
                "ISO-3166 alpha-2 (ex. 'SN,GN')."
            )
        self.phone_allowed_regions = ",".join(sorted(allowed))

        default_region = self.phone_default_region.strip().upper()
        if default_region not in allowed:
            raise ValueError(
                f"PHONE_DEFAULT_REGION='{self.phone_default_region}' doit faire "
                f"partie de PHONE_ALLOWED_REGIONS ({sorted(allowed)})."
            )
        self.phone_default_region = default_region
        return self

    @model_validator(mode="after")
    def _check_production_jwt_secret(self) -> "Settings":
        """
        En production, resserre les contraintes sur JWT_SECRET_KEY :
          - au moins 32 caractères ;
          - ne pas contenir un mot placeholder évident (changeme,
            secret, password, …), même noyé dans une chaîne plus
            longue — on bloque ainsi les secrets du type
            ``changeme-changeme-changeme-changeme``.

        Les autres environnements (dev, staging, test, CI) gardent le
        plancher de 16 caractères posé par secret_key_must_be_strong.
        """
        if self.environment != "production":
            return self

        if len(self.jwt_secret_key) < _JWT_SECRET_MIN_PROD:
            raise ValueError(
                f"JWT_SECRET_KEY doit faire au moins {_JWT_SECRET_MIN_PROD} caractères "
                "en production."
            )

        lowered = self.jwt_secret_key.lower()
        if any(placeholder in lowered for placeholder in _JWT_SECRET_PLACEHOLDERS):
            raise ValueError(
                "JWT_SECRET_KEY ressemble à une valeur placeholder "
                "(changeme, secret, password, …) : interdit en production. "
                "Générez un secret aléatoire (openssl rand -hex 32)."
            )

        return self

    # ── Properties calculées ──────────────────────────────────────────────────
    @property
    def cors_origins(self) -> list[str]:
        """
        Convertit la string "http://a.com,http://b.com"
        en liste Python ["http://a.com", "http://b.com"].
        Appelé comme un attribut : settings.cors_origins
        """
        return [origin.strip() for origin in self.allowed_origins.split(",")]

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_test(self) -> bool:
        return self.environment == "test"

    @property
    def passive_paths_set(self) -> frozenset[str]:
        """Retourne les chemins passifs sous forme d'ensemble, vides ignorés."""
        return frozenset(p.strip() for p in self.session_passive_paths.split(",") if p.strip())

    @property
    def push_enabled(self) -> bool:
        """Vrai si les trois clés VAPID sont renseignées.

        Évite d'exposer des routes qui échoueraient sans clés configurées
        et court-circuite l'envoi côté service — tout reste silencieux
        sans lever d'exception si la configuration est absente.
        """
        return bool(
            self.vapid_public_key.strip()
            and self.vapid_private_key.strip()
            and self.vapid_subject.strip()
        )

    @property
    def phone_allowed_regions_set(self) -> frozenset[str]:
        """Codes ISO-3166 alpha-2 acceptés pour les numéros stockés."""
        return frozenset(
            code.strip().upper() for code in self.phone_allowed_regions.split(",") if code.strip()
        )


# ── Instance unique ───────────────────────────────────────────────────────────
@lru_cache
def get_settings() -> Settings:
    """
    @lru_cache : Python met le résultat en cache après le premier appel.
    Tous les appels suivants retournent la même instance sans relire le .env.

    Usage dans une route FastAPI :
        from fastapi import Depends
        def ma_route(s: Settings = Depends(get_settings)):
            ...

    Usage direct (hors FastAPI) :
        from app.config import settings
        print(settings.app_name)
    """
    return Settings()


# Raccourci pratique — importable directement
settings = get_settings()
