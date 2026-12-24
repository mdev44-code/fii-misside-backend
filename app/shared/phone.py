"""
phone.py — Canonicalisation des numéros de téléphone.

Point d'entrée unique pour valider un numéro et le stocker en base
sous sa forme E.164 (``+221771234567``). Utilisé par :

- l'inscription (schémas ``RegisterFromInviteRequest``,
  ``RegisterFromGroupRequest``, ``RegisterFromGroupInviteRequest``) ;
- la mise à jour de profil (``UpdateProfileRequest``) ;
- le seed (``FIRST_ADMIN_PHONE``) ;
- le login, uniquement pour normaliser un identifiant local en forme
  internationale AVANT la clé de limiteur et la requête BDD.

Pour les écritures on exige un numéro international complet
(``default_region=None``) : saisir ``771234567`` seul n'est jamais
accepté. Côté login en revanche, on tolère la forme locale et on
applique la région configurée (``PHONE_DEFAULT_REGION``).
"""

from __future__ import annotations

import phonenumbers

from app.config import settings

# Espaces et séparateurs courants qu'on retire avant parsing. ``\u00A0`` est
# l'espace insécable que collent certains claviers Android.
_WHITESPACE_CHARS = (" ", "\t", "\u00a0", "\u202f")
_SEPARATOR_CHARS = ("-", ".", "(", ")")


def clean_phone(value: str) -> str:
    """Retire espaces (y compris insécables), tirets, points et parenthèses.

    Exposé pour le login : même quand ``canonicalize_phone`` échoue, le
    service de login hache cette forme nettoyée pour que le compteur du
    limiteur soit cohérent entre deux saisies équivalentes du même numéro
    (``+221 77 123 45 67`` et ``+221771234567`` tombent sur la même clé).
    """
    cleaned = value.strip() if isinstance(value, str) else ""
    for ch in _WHITESPACE_CHARS:
        cleaned = cleaned.replace(ch, "")
    for ch in _SEPARATOR_CHARS:
        cleaned = cleaned.replace(ch, "")
    return cleaned


# Alias interne pour les appels de ce module.
_clean = clean_phone


def canonicalize_phone(value: str, default_region: str | None = None) -> str:
    """Valide un numéro et renvoie sa forme E.164.

    Paramètres
    ----------
    value
        Le numéro saisi, éventuellement avec espaces, tirets, points,
        parenthèses, espace insécable.
    default_region
        Code ISO-3166 alpha-2 utilisé UNIQUEMENT si le numéro n'est pas
        déjà en format international (``+221…``). Les écritures doivent
        passer ``None`` pour exiger l'indicatif ; le login passe
        ``settings.phone_default_region`` pour accepter la forme locale.

    Lève ``ValueError`` avec un message clair en français dès que :
    - la chaîne est vide ou ne contient pas assez de chiffres ;
    - ``phonenumbers`` échoue à parser le numéro ;
    - ``phonenumbers.is_valid_number`` renvoie ``False`` ;
    - la région détectée n'appartient pas à ``PHONE_ALLOWED_REGIONS``.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Le numéro de téléphone est obligatoire.")

    cleaned = _clean(value)
    if not cleaned:
        raise ValueError("Le numéro de téléphone est obligatoire.")

    # La région par défaut n'est honorée QUE si le numéro n'est pas déjà
    # en format international : phonenumbers.parse l'ignore dès qu'il voit
    # un '+'. On formalise ici le même contrat pour les écritures qui
    # exigent explicitement l'indicatif.
    region = None if cleaned.startswith("+") else default_region
    if region is None and not cleaned.startswith("+"):
        raise ValueError(
            "Le numéro doit être au format international, précédé de l'indicatif "
            "(ex. +221771234567)."
        )

    try:
        parsed = phonenumbers.parse(cleaned, region)
    except phonenumbers.NumberParseException as exc:
        raise ValueError(
            "Numéro de téléphone invalide. Utilisez le format international "
            "(ex. +221771234567)."
        ) from exc

    if not phonenumbers.is_valid_number(parsed):
        raise ValueError(
            "Numéro de téléphone invalide. Vérifiez l'indicatif et la longueur."
        )

    detected_region = phonenumbers.region_code_for_number(parsed)
    allowed = settings.phone_allowed_regions_set
    if detected_region not in allowed:
        allowed_sorted = ", ".join(sorted(allowed))
        raise ValueError(
            f"Indicatif non autorisé. Pays acceptés : {allowed_sorted}."
        )

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
