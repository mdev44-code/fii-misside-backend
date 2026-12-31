"""push/schemas.py — Payloads pour les routes /notifications/push/*.

La validation côté schéma couvre :
  - le préfixe https:// obligatoire ;
  - les hôtes connus (FCM, Mozilla, Apple, WNS) ;
  - des longueurs maximales strictes pour éviter qu'un abonnement
    malveillant ne gonfle la table ou ne déborde les colonnes ;
  - un filtre anti-contournement : ``urllib.parse.urlparse`` traite
    ``https://127.0.0.1:6379\\@x.push.apple.com/a`` comme s'il pointait
    vers ``x.push.apple.com`` alors que ``requests`` (et donc
    ``pywebpush``) envoie vers ``127.0.0.1:6379``. On refuse donc tout
    caractère louche (``\\``, ``@``, espace, caractère de contrôle),
    puis on repasse l'URL par ``urllib3.util.parse_url`` — le même
    parseur que ``requests`` — et on n'autorise que ``https`` sans port
    ou avec le port 443 explicite.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from urllib3.util import parse_url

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

# Caractères qui ouvrent la porte aux contournements de parseur :
#   - ``\`` : certains parseurs confondent userinfo et host ;
#   - ``@`` : userinfo — jamais présent dans un endpoint push légitime ;
#   - espace : jamais présent non plus, mais certains parseurs le tolèrent.
_FORBIDDEN_CHARS: frozenset[str] = frozenset({"\\", "@", " "})


def _endpoint_is_accepted(url: str) -> bool:
    """Vrai si l'endpoint pointe sans ambiguïté vers un service push connu.

    L'URL est d'abord inspectée caractère par caractère (refus si l'un
    des ``_FORBIDDEN_CHARS`` ou n'importe quel caractère de contrôle y
    figure), puis parsée avec ``parse_url`` (urllib3) — exactement le
    même parseur que ``requests``, et donc que ``pywebpush``. Seules
    les combinaisons ``scheme=https`` + port omis ou 443 + hôte connu
    passent le filtre.
    """
    if not url:
        return False
    for ch in url:
        if ch in _FORBIDDEN_CHARS:
            return False
        # ``ord(ch) < 0x20`` couvre \n, \r, \t, \0, etc. ; 0x7f = DEL.
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            return False

    try:
        parsed = parse_url(url)
    except Exception:
        return False

    if parsed.scheme != "https":
        return False
    if parsed.port not in (None, 443):
        return False
    host = (parsed.host or "").lower()
    if not host:
        return False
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
