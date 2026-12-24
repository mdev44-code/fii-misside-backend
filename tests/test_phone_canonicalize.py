"""Tests de ``canonicalize_phone`` (app/shared/phone.py).

On fige ici le contrat appliqué à TOUTES les écritures :
inscription, profil, seed. Côté login, un test séparé couvre la
tolérance à la forme locale et l'égalité des clés de limiteur.
"""

from __future__ import annotations

import pytest

from app.shared.phone import canonicalize_phone, clean_phone


# ─────────────────────────────────────────────────────────────────────────────
# Numéros valides — format international obligatoire pour les écritures
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Sénégal — avec et sans espaces, variantes de séparateurs.
        ("+221771234567", "+221771234567"),
        ("+221 77 123 45 67", "+221771234567"),
        ("+221-77-123-45-67", "+221771234567"),
        ("+221.77.123.45.67", "+221771234567"),
        # Espace insécable (collé par certains claviers Android).
        ("+221\u00a077\u00a0123\u00a045\u00a067", "+221771234567"),
        # Parenthèses et espaces tabulés — nettoyés.
        ("(+221) 77 123 45 67", "+221771234567"),
        # Guinée.
        ("+224622123456", "+224622123456"),
        ("+224 622 12 34 56", "+224622123456"),
    ],
)
def test_canonicalize_write_accepts_international(raw: str, expected: str) -> None:
    assert canonicalize_phone(raw, default_region=None) == expected


# ─────────────────────────────────────────────────────────────────────────────
# Numéros refusés aux écritures
# ─────────────────────────────────────────────────────────────────────────────


def test_canonicalize_write_rejects_local_number() -> None:
    """Sans indicatif, les écritures refusent : pas de région par défaut."""
    with pytest.raises(ValueError) as exc_info:
        canonicalize_phone("771234567", default_region=None)
    assert "international" in str(exc_info.value).lower()


def test_canonicalize_write_rejects_local_number_with_spaces() -> None:
    with pytest.raises(ValueError):
        canonicalize_phone("77 123 45 67", default_region=None)


def test_canonicalize_rejects_other_country() -> None:
    """Un numéro français valide est hors des régions autorisées (SN,GN)."""
    with pytest.raises(ValueError) as exc_info:
        canonicalize_phone("+33612345678", default_region=None)
    msg = str(exc_info.value).lower()
    assert "indicatif" in msg or "pays" in msg


def test_canonicalize_rejects_too_short() -> None:
    with pytest.raises(ValueError):
        canonicalize_phone("+22177", default_region=None)


def test_canonicalize_rejects_letters() -> None:
    with pytest.raises(ValueError):
        canonicalize_phone("+221abc", default_region=None)


def test_canonicalize_rejects_empty_string() -> None:
    with pytest.raises(ValueError) as exc_info:
        canonicalize_phone("", default_region=None)
    assert "obligatoire" in str(exc_info.value).lower()


def test_canonicalize_rejects_only_whitespace() -> None:
    with pytest.raises(ValueError):
        canonicalize_phone("   \t\u00a0", default_region=None)


# ─────────────────────────────────────────────────────────────────────────────
# Région par défaut (login) — tolérance à la forme locale
# ─────────────────────────────────────────────────────────────────────────────


def test_canonicalize_login_accepts_local_with_default_region() -> None:
    """Avec la région par défaut, un numéro local SN devient E.164."""
    assert canonicalize_phone("771234567", default_region="SN") == "+221771234567"


def test_canonicalize_login_local_with_spaces() -> None:
    assert canonicalize_phone("77 123 45 67", default_region="SN") == "+221771234567"


def test_canonicalize_login_default_region_ignored_when_plus_present() -> None:
    """Un numéro déjà international ignore la région par défaut."""
    assert canonicalize_phone("+224622123456", default_region="SN") == "+224622123456"


def test_canonicalize_login_rejects_foreign_number_even_with_default_region() -> None:
    """La région par défaut n'ouvre jamais aux pays non autorisés."""
    with pytest.raises(ValueError):
        canonicalize_phone("+33612345678", default_region="SN")


# ─────────────────────────────────────────────────────────────────────────────
# clean_phone — garde-fou sur le texte nettoyé partagé par le limiteur
# ─────────────────────────────────────────────────────────────────────────────


def test_clean_phone_strips_whitespace_including_nbsp_and_separators() -> None:
    assert clean_phone("+221\u00a077 123-45.67") == "+221771234567"


def test_clean_phone_handles_non_string() -> None:
    # Défense en profondeur : si un appelant passe None, pas de crash.
    assert clean_phone(None) == ""  # type: ignore[arg-type]
