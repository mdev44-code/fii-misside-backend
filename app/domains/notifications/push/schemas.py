"""push/schemas.py — Payloads pour les routes /notifications/push/*.

La validation côté schéma couvre :
  - le préfixe https:// obligatoire ;
  - les hôtes connus (FCM, Mozilla, Apple, WNS) ;
  - des longueurs maximales strictes pour éviter qu'un abonnement
    malveillant ne gonfle la table ou ne déborde les colonnes.
"""

from __future__ import annotations

from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

# Hôtes acceptés pour la colonne ``endpoint``. Le service push d'Apple
# utilise des sous-domaines régionaux (``api.push.apple.com``,
# ``api-dev.push.apple.com``) : on autorise via suffixe.
_ALLOWED_EXACT_HOSTS: frozenset[str] = frozenset(
    {
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
    }
)
_ALLOWED_HOST_SUFFIXES: tuple[str, ...] = (
    ".push.apple.com",
    ".notify.windows.com",
)

# Longueurs max — p256dh mesure ≈87 caractères encodés, auth ≈22 ; l'endpoint
# dépasse rarement 500. On garde une marge sans dépasser la colonne.
_MAX_ENDPOINT_LEN = 1000
_MAX_P256DH_LEN = 255
_MAX_AUTH_LEN = 255


def _endpoint_is_accepted(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    host = parsed.hostname or ""
    if host in _ALLOWED_EXACT_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in _ALLOWED_HOST_SUFFIXES)


class SubscriptionKeys(BaseModel):
    p256dh: str = Field(..., min_length=1, max_length=_MAX_P256DH_LEN)
    auth: str = Field(..., min_length=1, max_length=_MAX_AUTH_LEN)


class SubscribeRequest(BaseModel):
    """Données envoyées par le service worker lors d'un ``subscribe()``.

    Format attendu : identique à ``PushSubscription.toJSON()`` côté navigateur.
    """

    endpoint: str = Field(..., min_length=1, max_length=_MAX_ENDPOINT_LEN)
    keys: SubscriptionKeys

    @field_validator("endpoint")
    @classmethod
    def _check_endpoint(cls, v: str) -> str:
        if not _endpoint_is_accepted(v):
            raise ValueError(
                "Endpoint push refusé : seuls les services FCM, Mozilla, "
                "Apple et Windows sont acceptés."
            )
        return v


class UnsubscribeRequest(BaseModel):
    """Suppression par endpoint — l'utilisateur ne peut effacer que le sien."""

    endpoint: str = Field(..., min_length=1, max_length=_MAX_ENDPOINT_LEN)


class PublicKeyResponse(BaseModel):
    """Clé publique VAPID à embarquer dans le service worker côté client."""

    public_key: str
    enabled: bool
