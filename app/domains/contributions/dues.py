"""contributions/dues.py — Échéances mensuelles de cotisation.

Point d'entrée unique : ``ensure_dues(db)``. Chaque appel est idempotent
grâce à l'unique ``(member_id, month, year)`` et un ``ON CONFLICT DO
NOTHING`` côté SQL : deux appels concurrents ne créent pas de doublon.

Règles implémentées :

- Le mois en cours est créé pour **chaque membre actif**.
- Le rattrapage des mois passés part du dernier mois généré
  GLOBALEMENT dans ``contribution_dues`` (toute la table), +1. Si la
  table est vide, le rattrapage part du mois d'initialisation de la
  caisse. Il n'y a donc jamais plus d'un cycle de rattrapage, quel que
  soit l'âge des différents membres.
- Caisse non initialisée → ne rien créer.
- Jamais d'échéance avant l'inscription du membre : on prend
  ``max(last_activated_at, joined_at, created_at)``. Un membre
  réactivé a ``last_activated_at`` postérieur à sa période d'inactivité :
  le rattrapage ne redescend donc pas dans cette période.
- Un mois antérieur à ``fixed_mode_started_at`` est traité en ``free``,
  même si le mode courant est ``fixed``.
- Ajoute aussi l'échéance manquante de toute cotisation CONFIRMED
  existante (sécurité : conservation de l'historique même si un mois
  passé sortait des bornes « normales »).

``ensure_dues`` doit être appelée :
- par le scheduler le 1er du mois à 00h05 ;
- avant chaque lecture ou enregistrement de cotisation / paiement ;
- AVANT tout changement de catégorie / de réglage / de statut d'un
  membre.

Un membre qui n'est plus actif voit son échéance du mois en cours
supprimée si elle est encore impayée ; les mois passés restent.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionCategory,
    ContributionDue,
    Member,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus
from app.shared.exceptions import BusinessRuleError


# ─────────────────────────────────────────────────────────────────────────────
# Helpers « index de mois »
# ─────────────────────────────────────────────────────────────────────────────
def _month_index(year: int, month: int) -> int:
    """Index monotone année*12 + (mois-1). Ordre total sur les mois."""
    return year * 12 + (month - 1)


def _from_index(idx: int) -> tuple[int, int]:
    """Convertit un index monotone en (year, month)."""
    y, m = divmod(idx, 12)
    return y, m + 1


def _member_start(member: Member) -> datetime | None:
    """Début effectif de cotisation d'un membre.

    Priorité stricte (le premier non-null gagne) :
      1. ``last_activated_at`` — horodatage de la dernière réactivation ;
         posé seulement lors d'un passage ``non-actif → active``. S'il est
         défini, le membre a été réactivé et c'est ce tampon qui compte,
         pour sauter la période d'inactivité.
      2. ``joined_at`` — finalisation de l'inscription.
      3. ``created_at`` — fallback historique si l'invitation n'a jamais
         été finalisée.

    On ne combine PAS ces trois champs via ``max`` : ``created_at`` est
    rempli par PostgreSQL à l'instant réel d'insertion (``func.now()``)
    et pollerait le résultat quand le membre a été inséré bien après son
    ``joined_at`` réel, ou en tests sous horloge gelée.
    """
    if member.last_activated_at is not None:
        return member.last_activated_at
    if member.joined_at is not None:
        return member.joined_at
    return getattr(member, "created_at", None)


# ─────────────────────────────────────────────────────────────────────────────
# ensure_dues
# ─────────────────────────────────────────────────────────────────────────────
async def ensure_dues(db: AsyncSession) -> None:
    """Génère les échéances manquantes de façon idempotente.

    N'écrit rien si :
      - les réglages de l'association ne sont pas chargeables (edge-case
        ``get_or_create`` non appelé) — on lit via ``select`` ; absence
        traitée comme « pas d'init » ;
      - la caisse n'est pas initialisée.

    Dans tous les autres cas, chaque membre actif a ses échéances
    manquantes créées, puis les mois correspondant à des cotisations
    confirmées sans échéance sont backfillés.
    """
    # 1) Réglages & caisse.
    settings_result = await db.execute(select(AssociationSettings))
    asso_settings = settings_result.scalar_one_or_none()
    if asso_settings is None:
        return

    balance_result = await db.execute(select(TreasuryBalance))
    balance = balance_result.scalar_one_or_none()
    if balance is None or balance.initialized_at is None:
        return

    treasury_initialized_at: datetime = balance.initialized_at
    contribution_mode = asso_settings.contribution_mode
    fixed_mode_started_at: datetime | None = asso_settings.fixed_mode_started_at

    now = datetime.now(UTC)
    current_year, current_month = now.year, now.month
    current_idx = _month_index(current_year, current_month)

    # 2) Membres actifs + leur catégorie.
    active_result = await db.execute(
        select(Member, ContributionCategory)
        .outerjoin(ContributionCategory, Member.category_id == ContributionCategory.id)
        .where(Member.status == MemberStatus.ACTIVE)
    )
    active_rows = active_result.all()

    # 3) Dernier mois généré GLOBALEMENT (toute la table).
    #    Le rattrapage part de ce mois + 1, quel que soit le membre.
    #    Si la table est vide, on part du mois d'initialisation caisse.
    #    Important : on borne par le mois courant (``current_idx``). Sans
    #    cette borne, dès qu'une échéance existe pour le mois courant
    #    (``dernier + 1 > current``), aucun membre ne recevrait le mois
    #    en cours — notamment un nouveau membre arrivé après la 1re
    #    génération, ou un membre réactivé dans le mois.
    latest_global_row = await db.execute(
        select(ContributionDue.year, ContributionDue.month)
        .order_by(ContributionDue.year.desc(), ContributionDue.month.desc())
        .limit(1)
    )
    row = latest_global_row.first()
    if row is None:
        global_start_idx = _month_index(treasury_initialized_at.year, treasury_initialized_at.month)
    else:
        global_start_idx = _month_index(row.year, row.month) + 1
    global_start_idx = min(global_start_idx, current_idx)

    rows_to_insert: list[dict] = []
    for member, category in active_rows:
        m_start = _member_start(member)
        if m_start is None:
            continue
        member_start_idx = _month_index(m_start.year, m_start.month)

        # Borne basse combinée : jamais avant l'inscription/réactivation du
        # membre, jamais avant le rattrapage global. Le mois en cours est
        # systématiquement touché (``current_idx`` inclus dans la boucle).
        floor = max(global_start_idx, member_start_idx)

        if floor > current_idx:
            # Membre dont la (ré)activation est future ou postérieure au
            # mois courant — rien à générer.
            continue

        for idx in range(floor, current_idx + 1):
            y, m = _from_index(idx)
            mode_for_month = _mode_for_month(contribution_mode, fixed_mode_started_at, y, m)
            expected, cat_id, cat_name = _expected_for_month(mode_for_month, category)
            rows_to_insert.append(
                {
                    "id": uuid.uuid4(),
                    "member_id": member.id,
                    "month": m,
                    "year": y,
                    "mode": mode_for_month,
                    "category_id": cat_id,
                    "category_name": cat_name,
                    "expected_amount": expected,
                }
            )

    if rows_to_insert:
        stmt = pg_insert(ContributionDue).values(rows_to_insert)
        stmt = stmt.on_conflict_do_nothing(
            index_elements=["member_id", "month", "year"],
        )
        await db.execute(stmt)

    # 4) Backfill : toute cotisation CONFIRMED sans échéance correspondante.
    # On s'appuie sur l'unique (member_id, month, year) : un SELECT
    # anti-join fait l'affaire. (Les lignes à écrire sont souvent peu
    # nombreuses, voire nulles.)
    missing_result = await db.execute(
        select(
            Contribution.member_id,
            Contribution.contribution_month,
            Contribution.contribution_year,
            Contribution.contribution_mode,
            Contribution.expected_amount,
        )
        .outerjoin(
            ContributionDue,
            and_(
                ContributionDue.member_id == Contribution.member_id,
                ContributionDue.month == Contribution.contribution_month,
                ContributionDue.year == Contribution.contribution_year,
            ),
        )
        .where(
            Contribution.status == ContributionStatus.CONFIRMED,
            ContributionDue.id.is_(None),
        )
    )
    missing = missing_result.all()
    if missing:
        backfill_rows: list[dict] = []
        for member_id, month, year, c_mode, c_expected in missing:
            backfill_rows.append(
                {
                    "id": uuid.uuid4(),
                    "member_id": member_id,
                    "month": month,
                    "year": year,
                    "mode": c_mode or "free",
                    "category_id": None,
                    "category_name": None,
                    "expected_amount": (float(c_expected) if c_expected is not None else None),
                }
            )
        stmt2 = pg_insert(ContributionDue).values(backfill_rows)
        stmt2 = stmt2.on_conflict_do_nothing(
            index_elements=["member_id", "month", "year"],
        )
        await db.execute(stmt2)


def _mode_for_month(
    current_mode: str,
    fixed_mode_started_at: datetime | None,
    year: int,
    month: int,
) -> str:
    """Mode d'un mois : ``free`` avant ``fixed_mode_started_at``, sinon le mode courant.

    Si le mode courant est ``free``, c'est toujours ``free``.
    """
    if current_mode != "fixed":
        return "free"
    if fixed_mode_started_at is None:
        return "free"
    fixed_start_idx = _month_index(fixed_mode_started_at.year, fixed_mode_started_at.month)
    if _month_index(year, month) < fixed_start_idx:
        return "free"
    return "fixed"


def _expected_for_month(
    mode_for_month: str,
    category: ContributionCategory | None,
) -> tuple[float | None, uuid.UUID | None, str | None]:
    """Montant attendu + snapshot catégorie selon le mode du mois."""
    if mode_for_month != "fixed":
        return None, None, None
    if category is None:
        return None, None, None
    return float(category.amount), category.id, category.name


# ─────────────────────────────────────────────────────────────────────────────
# Mutations ciblées sur l'échéance du mois en cours
# ─────────────────────────────────────────────────────────────────────────────
async def is_paid(db: AsyncSession, *, member_id: uuid.UUID, month: int, year: int) -> bool:
    """Vrai si une cotisation CONFIRMED existe pour ce membre et ce mois."""
    result = await db.execute(
        select(Contribution.id).where(
            Contribution.member_id == member_id,
            Contribution.contribution_month == month,
            Contribution.contribution_year == year,
            Contribution.status == ContributionStatus.CONFIRMED,
        )
    )
    return result.scalar_one_or_none() is not None


async def delete_current_due_if_unpaid(db: AsyncSession, *, member_id: uuid.UUID) -> None:
    """Supprime l'échéance du mois en cours si elle est impayée.

    Appelée quand un membre bascule d'actif à non-actif.
    """
    now = datetime.now(UTC)
    if await is_paid(db, member_id=member_id, month=now.month, year=now.year):
        return
    await db.execute(
        delete(ContributionDue).where(
            ContributionDue.member_id == member_id,
            ContributionDue.month == now.month,
            ContributionDue.year == now.year,
        )
    )


async def refresh_current_due_for_member(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
) -> None:
    """Met à jour l'échéance du mois en cours d'un membre si impayée.

    Appelée après un changement de catégorie du membre, ou juste après
    le passage free → fixed (via ``refresh_all_current_fixed_dues``).
    Ne touche JAMAIS un mois passé déjà chiffré, ni un mois payé.
    """
    now = datetime.now(UTC)
    if await is_paid(db, member_id=member_id, month=now.month, year=now.year):
        return

    due_result = await db.execute(
        select(ContributionDue).where(
            ContributionDue.member_id == member_id,
            ContributionDue.month == now.month,
            ContributionDue.year == now.year,
        )
    )
    due = due_result.scalar_one_or_none()
    if due is None:
        return

    # Mode courant pour ce mois.
    settings_result = await db.execute(select(AssociationSettings))
    asso_settings = settings_result.scalar_one_or_none()
    if asso_settings is None:
        return
    mode_for_month = _mode_for_month(
        asso_settings.contribution_mode,
        asso_settings.fixed_mode_started_at,
        now.year,
        now.month,
    )

    # Nouvelle catégorie du membre.
    member_result = await db.execute(select(Member).where(Member.id == member_id))
    member = member_result.scalar_one_or_none()
    category: ContributionCategory | None = None
    if member is not None and member.category_id is not None:
        cat_result = await db.execute(
            select(ContributionCategory).where(ContributionCategory.id == member.category_id)
        )
        category = cat_result.scalar_one_or_none()

    expected, cat_id, cat_name = _expected_for_month(mode_for_month, category)
    due.mode = mode_for_month
    due.category_id = cat_id
    due.category_name = cat_name
    due.expected_amount = expected


async def refresh_current_due_for_category(
    db: AsyncSession,
    *,
    category_id: uuid.UUID,
) -> None:
    """Rafraîchit l'échéance du mois en cours de tous les membres de cette
    catégorie (s'ils ont une échéance impayée).

    Appelée après changement du montant d'une catégorie.
    """
    now = datetime.now(UTC)

    # Mois courant en mode fixe ? Si non, rien à faire.
    settings_result = await db.execute(select(AssociationSettings))
    asso_settings = settings_result.scalar_one_or_none()
    if asso_settings is None:
        return
    mode_for_month = _mode_for_month(
        asso_settings.contribution_mode,
        asso_settings.fixed_mode_started_at,
        now.year,
        now.month,
    )
    if mode_for_month != "fixed":
        return

    cat_result = await db.execute(
        select(ContributionCategory).where(ContributionCategory.id == category_id)
    )
    category = cat_result.scalar_one_or_none()
    if category is None:
        return

    # Membres de cette catégorie.
    members_result = await db.execute(
        select(Member.id).where(
            Member.category_id == category_id,
            Member.status == MemberStatus.ACTIVE,
        )
    )
    member_ids = [mid for (mid,) in members_result.all()]
    if not member_ids:
        return

    # IDs des cotisations CONFIRMED pour ce mois : à exclure.
    paid_result = await db.execute(
        select(Contribution.member_id).where(
            Contribution.member_id.in_(member_ids),
            Contribution.contribution_month == now.month,
            Contribution.contribution_year == now.year,
            Contribution.status == ContributionStatus.CONFIRMED,
        )
    )
    paid_ids = {mid for (mid,) in paid_result.all()}
    unpaid_ids = [mid for mid in member_ids if mid not in paid_ids]
    if not unpaid_ids:
        return

    # Charge les dues du mois courant pour ces membres.
    dues_result = await db.execute(
        select(ContributionDue).where(
            ContributionDue.member_id.in_(unpaid_ids),
            ContributionDue.month == now.month,
            ContributionDue.year == now.year,
        )
    )
    for due in dues_result.scalars().all():
        due.mode = "fixed"
        due.category_id = category.id
        due.category_name = category.name
        due.expected_amount = float(category.amount)


async def refresh_all_current_fixed_dues(db: AsyncSession) -> None:
    """Chiffre l'échéance impayée du mois en cours de chaque membre actif
    classé après un passage free → fixed."""
    members_result = await db.execute(select(Member.id).where(Member.status == MemberStatus.ACTIVE))
    for (mid,) in members_result.all():
        await refresh_current_due_for_member(db, member_id=mid)


async def fill_null_fixed_dues_for_member(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
) -> None:
    """Après classement, remplit les échéances FIXE encore NULL (montant
    absent faute de catégorie au moment de la génération).

    Ne touche pas aux échéances déjà chiffrées, ni aux mois payés.
    """
    member_result = await db.execute(select(Member).where(Member.id == member_id))
    member = member_result.scalar_one_or_none()
    if member is None or member.category_id is None:
        return
    cat_result = await db.execute(
        select(ContributionCategory).where(ContributionCategory.id == member.category_id)
    )
    category = cat_result.scalar_one_or_none()
    if category is None:
        return

    # Mois payés CONFIRMED : exclus.
    paid_result = await db.execute(
        select(Contribution.contribution_month, Contribution.contribution_year).where(
            Contribution.member_id == member_id,
            Contribution.status == ContributionStatus.CONFIRMED,
        )
    )
    paid_set: set[tuple[int, int]] = {(m, y) for m, y in paid_result.all()}

    dues_result = await db.execute(
        select(ContributionDue).where(
            ContributionDue.member_id == member_id,
            ContributionDue.mode == "fixed",
            ContributionDue.expected_amount.is_(None),
        )
    )
    for due in dues_result.scalars().all():
        if (due.month, due.year) in paid_set:
            continue
        due.category_id = category.id
        due.category_name = category.name
        due.expected_amount = float(category.amount)


# ─────────────────────────────────────────────────────────────────────────────
# Dette (= échéance FIXE d'un mois passé sans cotisation confirmée)
# ─────────────────────────────────────────────────────────────────────────────
async def member_fixed_debts(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
) -> list[ContributionDue]:
    """Liste ordonnée (du plus ancien au plus récent) des dettes FIXE du membre.

    Une dette est l'échéance d'un mois PASSÉ (strictement < mois en
    cours) de mode ``fixed`` SANS cotisation CONFIRMED pour (member, month, year).
    Un mois free n'est jamais une dette.
    """
    now = datetime.now(UTC)
    current_idx = _month_index(now.year, now.month)

    # Mois CONFIRMED pour ce membre.
    paid_result = await db.execute(
        select(Contribution.contribution_month, Contribution.contribution_year).where(
            Contribution.member_id == member_id,
            Contribution.status == ContributionStatus.CONFIRMED,
        )
    )
    paid_set: set[tuple[int, int]] = {(m, y) for m, y in paid_result.all()}

    dues_result = await db.execute(
        select(ContributionDue)
        .where(
            ContributionDue.member_id == member_id,
            ContributionDue.mode == "fixed",
        )
        .order_by(ContributionDue.year.asc(), ContributionDue.month.asc())
    )
    debts: list[ContributionDue] = []
    for due in dues_result.scalars().all():
        if _month_index(due.year, due.month) >= current_idx:
            continue
        if (due.month, due.year) in paid_set:
            continue
        debts.append(due)
    return debts


async def ensure_fixed_payment_allowed(
    db: AsyncSession,
    *,
    member: Member,
    month: int,
    year: int,
    client_amount: float | None = None,
) -> tuple[float, ContributionDue]:
    """Valide qu'un paiement FIXE du mois courant est recevable pour ce membre.

    Règles communes à ``confirm_deposit`` et ``add_contribution_by_treasurer`` :
      - le membre a une catégorie ;
      - il n'a aucune dette FIXE en attente (via ``member_fixed_debts``) ;
      - une échéance existe pour (member, month, year) avec un montant attendu ;
      - si ``client_amount`` est fourni, il DOIT être strictement égal à
        l'échéance (tolérance 1 centime pour absorber les arrondis float).

    ``ensure_dues`` DOIT avoir été appelée au préalable.
    Lève ``BusinessRuleError`` sans écrire en cas de refus. Renvoie
    ``(expected_amount, due)`` en cas de succès.
    """
    if member.category_id is None:
        raise BusinessRuleError(
            f"{member.full_name} n'a pas de catégorie : "
            "classez-le avant d'enregistrer sa cotisation."
        )

    debts = await member_fixed_debts(db, member_id=member.id)
    if debts:
        raise BusinessRuleError(
            f"{member.full_name} a des mois d'arriérés à régler avant "
            "sa cotisation du mois en cours."
        )

    due_result = await db.execute(
        select(ContributionDue).where(
            ContributionDue.member_id == member.id,
            ContributionDue.month == month,
            ContributionDue.year == year,
        )
    )
    due = due_result.scalar_one_or_none()
    if due is None or due.expected_amount is None:
        raise BusinessRuleError(
            "Aucun montant attendu n'est fixé pour ce mois. Vérifiez la catégorie du membre."
        )

    expected = float(due.expected_amount)
    if client_amount is not None and abs(float(client_amount) - expected) > 0.01:
        raise BusinessRuleError(
            f"Montant incorrect pour {member.full_name} : "
            f"attendu {expected:,.0f} FCFA, reçu {float(client_amount):,.0f} FCFA."
        )
    return expected, due


async def ensure_dues_from_sql(db: AsyncSession) -> None:
    """Variante purement SQL — conservée pour le scheduler qui ouvre sa
    propre session. Appelle ``ensure_dues`` ; nom distinct pour rendre
    explicite le site d'appel.
    """
    # Dédoublonnage avec INSERT ... ON CONFLICT : la logique Python
    # suffit, mais une passe SQL rapide peut être ajoutée plus tard si
    # le volume le justifie.
    await ensure_dues(db)
    # Suppression des échéances impayées du mois en cours des membres
    # devenus non-actifs (safety : couvre le cas où un changement de
    # statut aurait sauté le helper ``on_member_status_change``).
    now = datetime.now(UTC)
    inactive_q = select(Member.id).where(Member.status != MemberStatus.ACTIVE)
    inactive_ids = [mid for (mid,) in (await db.execute(inactive_q)).all()]
    if inactive_ids:
        # Ne supprime QUE les mois impayés.
        paid_q = select(Contribution.member_id).where(
            Contribution.member_id.in_(inactive_ids),
            Contribution.contribution_month == now.month,
            Contribution.contribution_year == now.year,
            Contribution.status == ContributionStatus.CONFIRMED,
        )
        paid_ids = {mid for (mid,) in (await db.execute(paid_q)).all()}
        to_delete = [mid for mid in inactive_ids if mid not in paid_ids]
        if to_delete:
            await db.execute(
                delete(ContributionDue).where(
                    ContributionDue.member_id.in_(to_delete),
                    ContributionDue.month == now.month,
                    ContributionDue.year == now.year,
                )
            )
