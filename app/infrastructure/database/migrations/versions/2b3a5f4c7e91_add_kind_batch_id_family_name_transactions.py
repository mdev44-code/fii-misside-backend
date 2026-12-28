"""add kind, batch_id, family_name to transactions

Revision ID: 2b3a5f4c7e91
Revises: 07f15627aedf
Create Date: 2026-12-28 00:00:00.000000

Ajoute trois colonnes à ``transactions`` pour permettre l'affichage
groupé de l'historique (une opération = une action du trésorier), sans
toucher à la comptabilité : la table conserve une ligne par membre
et par mois, la seule nouveauté est l'étiquetage.

- ``kind``        : nature métier (deposit | family | arrears | expense | init) ;
- ``batch_id``    : UUID partagé par toutes les lignes d'une même action ;
- ``family_name`` : snapshot du nom de famille au moment du dépôt familial.

Deux index sont créés :
- ``(performed_at DESC, id DESC)`` pour la pagination stable ;
- ``(batch_id)`` pour le regroupement.

L'upgrade reprend l'existant : il mappe les anciens ``type`` et parse
les descriptions historiques pour identifier les cotisations familiales
(``Cotisation familiale — <famille> — <membre> — MM/YYYY``) et les
arriérés (``Arriéré <nom> — MM/YYYY`` liés à une Contribution).
Pour ces deux formats, les lignes qui partagent ``performed_at``,
``performed_by`` et la famille / le membre sont regroupées sous un
même ``batch_id``. Les autres dépôts restent de ``kind=deposit``, sans
``batch_id``. ``kind`` passe en NOT NULL à la fin.

Un dépôt individuel accepte une description libre : on ne se fie donc
PAS à un simple préfixe. Le motif est vérifié dans sa totalité via une
regex POSIX ancrée (``^…$``) côté PostgreSQL, et on exige en plus pour
les arriérés qu'une Contribution soit liée à la transaction. Montants,
``balance_after`` et descriptions ne sont jamais modifiés.

Le downgrade supprime uniquement les deux index et les trois colonnes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2b3a5f4c7e91"
down_revision: str | Sequence[str] | None = "07f15627aedf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Motifs complets (ancrés) — on ne fait pas confiance aux descriptions
# saisies librement par le trésorier.
_FAMILY_DESC_REGEX = r"^Cotisation familiale — (.+) — (.+) — ([0-9]{2})/([0-9]{4})$"
_ARREARS_DESC_REGEX = r"^Arriéré (.+) — ([0-9]{2})/([0-9]{4})$"


def upgrade() -> None:
    """Upgrade schema."""
    # 1) Ajout des colonnes en nullable (le NOT NULL arrive après backfill).
    op.add_column(
        "transactions",
        sa.Column("kind", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column("batch_id", sa.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column("family_name", sa.String(length=150), nullable=True),
    )

    bind = op.get_bind()

    # 2) Mappe les anciens ``type`` vers ``kind``.
    #    - ``adjustment`` → ``init`` (seul usage de ``type=adjustment`` à ce jour)
    #    - ``expense``    → ``expense``
    #    - ``deposit``    → ``deposit`` par défaut ; raffiné plus bas.
    bind.execute(
        sa.text(
            """
            UPDATE transactions
            SET kind = CASE
                WHEN type = 'adjustment' THEN 'init'
                WHEN type = 'expense'    THEN 'expense'
                ELSE                           'deposit'
            END
            WHERE kind IS NULL
            """
        )
    )

    # 3) Reclasse en ``family`` les dépôts dont la description correspond
    #    EXACTEMENT au format « Cotisation familiale — <famille> — <membre> — MM/YYYY ».
    #    On en profite pour extraire le nom de famille vers ``family_name``.
    bind.execute(
        sa.text(
            """
            UPDATE transactions
            SET kind = 'family',
                family_name = substring(description from :pattern_family_name)
            WHERE type = 'deposit'
              AND description ~ :pattern_family_full
            """
        ),
        {
            # Capture la famille (groupe 1) : substring retourne le 1er groupe.
            "pattern_family_name": r"^Cotisation familiale — (.+) — .+ — [0-9]{2}/[0-9]{4}$",
            "pattern_family_full": _FAMILY_DESC_REGEX,
        },
    )

    # 4) Reclasse en ``arrears`` les dépôts dont la description correspond
    #    au format « Arriéré <nom> — MM/YYYY » ET qui sont liés à une
    #    Contribution. Le lien avec ``contributions`` évite qu'un dépôt
    #    libre imitant le format soit mal classé.
    bind.execute(
        sa.text(
            """
            UPDATE transactions AS t
            SET kind = 'arrears'
            FROM contributions AS c
            WHERE c.transaction_id = t.id
              AND t.type = 'deposit'
              AND t.description ~ :pattern_arrears
            """
        ),
        {"pattern_arrears": _ARREARS_DESC_REGEX},
    )

    # 5) Backfill ``batch_id`` : une seule UUID pour toutes les lignes
    #    d'un même « enregistrement ». On s'appuie sur (performed_at,
    #    performed_by, famille/membre) comme clé de regroupement :
    #    - family  : (performed_at, performed_by, family_name)
    #    - arrears : (performed_at, performed_by, member_id)
    #    ``gen_random_uuid()`` est VOLATILE : PostgreSQL peut l'inliner
    #    et le ré-évaluer par ligne, ce qui casse le partage d'UUID
    #    au sein d'un groupe. On passe donc par une CTE ``MATERIALIZED``
    #    (PG 12+), qui matérialise le résultat côté exécution.

    # pgcrypto fournit gen_random_uuid() ; sur PostgreSQL 13+ il est
    # souvent déjà activé, mais on s'assure de sa disponibilité.
    bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))

    bind.execute(
        sa.text(
            """
            WITH g AS MATERIALIZED (
                SELECT performed_at, performed_by, family_name,
                       gen_random_uuid() AS batch_id
                FROM transactions
                WHERE kind = 'family' AND family_name IS NOT NULL
                GROUP BY performed_at, performed_by, family_name
            )
            UPDATE transactions AS t
            SET batch_id = g.batch_id
            FROM g
            WHERE t.kind = 'family'
              AND t.family_name IS NOT NULL
              AND t.performed_at = g.performed_at
              AND t.performed_by = g.performed_by
              AND t.family_name = g.family_name
            """
        )
    )

    bind.execute(
        sa.text(
            """
            WITH g AS MATERIALIZED (
                SELECT performed_at, performed_by, member_id,
                       gen_random_uuid() AS batch_id
                FROM transactions
                WHERE kind = 'arrears' AND member_id IS NOT NULL
                GROUP BY performed_at, performed_by, member_id
            )
            UPDATE transactions AS t
            SET batch_id = g.batch_id
            FROM g
            WHERE t.kind = 'arrears'
              AND t.member_id IS NOT NULL
              AND t.performed_at = g.performed_at
              AND t.performed_by = g.performed_by
              AND t.member_id = g.member_id
            """
        )
    )

    # 6) Verrou final : ``kind`` devient NOT NULL — le backfill ci-dessus
    #    a garanti qu'aucune ligne n'est NULL.
    op.alter_column("transactions", "kind", existing_type=sa.String(length=20), nullable=False)

    # 7) Index : pagination stable et regroupement par batch.
    #    ``performed_at`` et ``id`` en DESC pour le curseur
    #    (performed_at DESC, group_key DESC).
    op.create_index(
        "ix_transactions_perfat_id_desc",
        "transactions",
        [sa.text("performed_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_transactions_batch_id",
        "transactions",
        ["batch_id"],
    )


def downgrade() -> None:
    """Downgrade schema.

    Supprime les deux index et les trois colonnes. Les données backfillées
    (``kind``, ``batch_id``, ``family_name``) sont donc perdues ; comme
    elles sont dérivées d'autres colonnes (type, description, lien
    contribution), un ré-``upgrade`` les reconstruit.
    """
    op.drop_index("ix_transactions_batch_id", table_name="transactions")
    op.drop_index("ix_transactions_perfat_id_desc", table_name="transactions")
    op.drop_column("transactions", "family_name")
    op.drop_column("transactions", "batch_id")
    op.drop_column("transactions", "kind")
