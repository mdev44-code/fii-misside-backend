"""add contribution categories, dues and fixed mode marker

Revision ID: 3f8c21ab09d4
Revises: 2b3a5f4c7e91
Create Date: 2026-12-29 00:00:00.000000

Introduit la cotisation fixe « par catégories » avec échéances mensuelles.

- ``contribution_categories`` : catégories tarifaires (nom unique, montant > 0).
- ``members.category_id`` : FK nullable vers ``contribution_categories`` avec
  ``ondelete='RESTRICT'`` — un membre appartient à au plus une catégorie
  mais plusieurs membres partagent la même catégorie ; seul un simple
  INDEX non unique est posé pour accélérer la liste par catégorie.
- ``members.last_activated_at`` : horodatage de la dernière transition
  vers ``active`` ; ``NULL`` tant que le membre n'a jamais été
  désactivé. ``ensure_dues`` l'utilise pour ne pas rattraper les mois
  pendant lesquels le membre était inactif.
- ``contribution_dues`` : échéance mensuelle (unique par membre/mois/année)
  avec snapshot du mode, de la catégorie et du montant attendu.
- ``association_settings.fixed_mode_started_at`` : date du passage le plus
  récent free → fixed ; vidé au retour en free.

Le downgrade retire ces objets.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f8c21ab09d4"
down_revision: str | Sequence[str] | None = "2b3a5f4c7e91"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # 1) Catégories de cotisation.
    op.create_table(
        "contribution_categories",
        sa.Column("id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name="ck_contribution_categories_amount_positive"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_contribution_categories_name"),
    )
    op.create_index(
        op.f("ix_contribution_categories_name"),
        "contribution_categories",
        ["name"],
        unique=True,
    )

    # 2) members.category_id : FK nullable, ondelete RESTRICT.
    op.add_column(
        "members",
        sa.Column("category_id", sa.UUID(as_uuid=True), nullable=True),
    )
    op.create_index(
        op.f("ix_members_category_id"),
        "members",
        ["category_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_members_category_id",
        "members",
        "contribution_categories",
        ["category_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # 3) members.last_activated_at : horodatage de la dernière (ré)activation.
    #    NULL pour les membres jamais désactivés.
    op.add_column(
        "members",
        sa.Column("last_activated_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 4) association_settings.fixed_mode_started_at.
    op.add_column(
        "association_settings",
        sa.Column("fixed_mode_started_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 5) contribution_dues : échéance mensuelle par membre.
    op.create_table(
        "contribution_dues",
        sa.Column("id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("member_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=10), nullable=False),
        sa.Column("category_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column("category_name", sa.String(length=100), nullable=True),
        sa.Column("expected_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["contribution_categories.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "member_id",
            "month",
            "year",
            name="uq_contribution_due_member_month_year",
        ),
    )
    op.create_index(
        op.f("ix_contribution_dues_member_id"),
        "contribution_dues",
        ["member_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_contribution_dues_member_id"), table_name="contribution_dues")
    op.drop_table("contribution_dues")

    op.drop_column("association_settings", "fixed_mode_started_at")

    op.drop_column("members", "last_activated_at")

    op.drop_constraint("fk_members_category_id", "members", type_="foreignkey")
    op.drop_index(op.f("ix_members_category_id"), table_name="members")
    op.drop_column("members", "category_id")

    op.drop_index(
        op.f("ix_contribution_categories_name"),
        table_name="contribution_categories",
    )
    op.drop_table("contribution_categories")
