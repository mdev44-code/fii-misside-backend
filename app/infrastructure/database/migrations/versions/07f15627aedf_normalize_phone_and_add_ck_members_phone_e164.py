"""normalize phone numbers and add ck_members_phone_e164

Revision ID: 07f15627aedf
Revises: 0bfc0708a543
Create Date: 2026-12-24 00:00:00.000000

Normalise les numéros existants dans ``members.phone_number`` en supprimant
tous les caractères qui ne sont ni des chiffres ni ``+``, puis ajoute une
contrainte CHECK ``ck_members_phone_e164`` au format E.164 générique
(``^\\+[0-9]{8,15}$``). Le regex est volontairement neutre (aucun pays codé
en dur) : ajouter plus tard la prise en charge d'un pays supplémentaire ne
nécessitera pas de nouvelle migration.

La migration refuse de s'exécuter s'il reste, après normalisation :

* des numéros qui ne respectent pas le format E.164 générique ;
* des doublons apparus parce que deux numéros différents convergeraient vers
  la même forme canonique.

Dans les deux cas elle lève une ``RuntimeError`` avec le COMPTE seul,
jamais le contenu des numéros ni les identifiants des membres. Le rollback
transactionnel d'Alembic annule alors toute la migration : ni les données,
ni ``alembic_version``, ne sont modifiées.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "07f15627aedf"
down_revision: str | Sequence[str] | None = "0bfc0708a543"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_E164_REGEX = r"^\+[0-9]{8,15}$"
_STRIP_REGEX = r"[^0-9+]"


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()

    duplicates = bind.execute(
        sa.text(
            """
            SELECT COUNT(*) FROM (
                SELECT regexp_replace(phone_number, :strip, '', 'g') AS canonical
                FROM members
                GROUP BY canonical
                HAVING COUNT(*) > 1
            ) AS dup
            """
        ),
        {"strip": _STRIP_REGEX},
    ).scalar_one()

    if duplicates:
        raise RuntimeError(
            "Migration abandonnée : la normalisation produirait "
            f"{duplicates} groupe(s) de numéros en doublon dans members.phone_number. "
            "Corrige ces conflits manuellement avant de rejouer la migration."
        )

    bind.execute(
        sa.text(
            "UPDATE members "
            "SET phone_number = regexp_replace(phone_number, :strip, '', 'g') "
            "WHERE phone_number ~ :strip"
        ),
        {"strip": _STRIP_REGEX},
    )

    invalid = bind.execute(
        sa.text("SELECT COUNT(*) FROM members WHERE phone_number !~ :pattern"),
        {"pattern": _E164_REGEX},
    ).scalar_one()

    if invalid:
        raise RuntimeError(
            "Migration abandonnée : "
            f"{invalid} numéro(s) de members.phone_number ne respectent pas "
            "le format E.164 générique (+ suivi de 8 à 15 chiffres) même "
            "après normalisation. Corrige ces numéros manuellement avant "
            "de rejouer la migration."
        )

    op.create_check_constraint(
        "ck_members_phone_e164",
        "members",
        r"phone_number ~ '^\+[0-9]{8,15}$'",
    )


def downgrade() -> None:
    """Downgrade schema.

    Supprime uniquement la contrainte ``ck_members_phone_e164``. La
    normalisation des données appliquée dans ``upgrade()`` n'est PAS
    annulée : elle est irréversible par nature (on ne peut pas retrouver
    les espaces/tirets originellement présents dans les numéros).
    """
    op.drop_constraint("ck_members_phone_e164", "members", type_="check")
