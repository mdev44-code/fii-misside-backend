from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domains.contributions.dues import ensure_dues, member_fixed_debts
from app.domains.families.schemas import (
    AddFamilyMembersRequest,
    CreateFamilyRequest,
    FamilyContributionRequest,
    FamilyContributionResponse,
    FamilyResponse,
    UpdateFamilyRequest,
)
from app.domains.notifications.service import NotificationService
from app.domains.treasury.service import require_initialized_balance
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionDue,
    Family,
    FamilyMember,
    Member,
    Transaction,
)
from app.shared.enums import ContributionStatus, MemberStatus, TransactionKind
from app.shared.exceptions import (
    BusinessRuleError,
    ConflictError,
    NotFoundError,
)


class FamilyService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ─────────────────────────────────────────────────────────────────────────
    # CRUD — FAMILLE
    # ─────────────────────────────────────────────────────────────────────────

    async def create_family(
        self,
        data: CreateFamilyRequest,
        created_by: Member,
    ) -> FamilyResponse:
        # Vérifie l'unicité du nom
        existing = await self._db.execute(select(Family).where(Family.name.ilike(data.name)))
        if existing.scalar_one_or_none():
            raise ConflictError(f"Une famille avec le nom '{data.name}' existe déjà")

        family = Family(
            name=data.name.strip(),
            created_by=created_by.id,
        )
        self._db.add(family)
        await self._db.flush()

        return await self._build_response(family)

    async def get_family(self, family_id: str) -> FamilyResponse:
        family = await self._get_family_or_404(family_id)
        return await self._build_response(family)

    async def list_families(self) -> list[FamilyResponse]:
        result = await self._db.execute(
            select(Family)
            .options(selectinload(Family.family_members).selectinload(FamilyMember.member))
            .order_by(Family.name)
        )
        families = result.scalars().all()
        return [await self._build_response(f) for f in families]

    async def update_family(
        self,
        family_id: str,
        data: UpdateFamilyRequest,
    ) -> FamilyResponse:
        family = await self._get_family_or_404(family_id)

        if data.name is not None:
            name_stripped = data.name.strip()
            if name_stripped.lower() != family.name.lower():
                existing = await self._db.execute(
                    select(Family).where(
                        Family.name.ilike(name_stripped),
                        Family.id != family.id,
                    )
                )
                if existing.scalar_one_or_none():
                    raise ConflictError(f"Une famille avec le nom '{name_stripped}' existe déjà")
            family.name = name_stripped

        await self._db.flush()
        await self._db.refresh(family)
        return await self._build_response(family)

    async def delete_family(self, family_id: str) -> None:
        family = await self._get_family_or_404(family_id)
        await self._db.delete(family)
        await self._db.flush()

    # ─────────────────────────────────────────────────────────────────────────
    # GESTION DES MEMBRES D'UNE FAMILLE
    # ─────────────────────────────────────────────────────────────────────────

    async def add_members(
        self,
        family_id: str,
        data: AddFamilyMembersRequest,
    ) -> FamilyResponse:
        family = await self._get_family_or_404(family_id)

        for member_id_str in data.member_ids:
            try:
                member_uuid = uuid.UUID(member_id_str)
            except ValueError as exc:
                raise BusinessRuleError(f"UUID membre invalide : {member_id_str}") from exc

            # Vérifie que le membre existe
            member_result = await self._db.execute(select(Member).where(Member.id == member_uuid))
            member = member_result.scalar_one_or_none()
            if not member:
                raise NotFoundError("Membre", member_id_str)

            # Vérifie doublon dans la famille
            existing = await self._db.execute(
                select(FamilyMember).where(
                    FamilyMember.family_id == family.id,
                    FamilyMember.member_id == member_uuid,
                )
            )
            if existing.scalar_one_or_none():
                # Idempotent : on passe sans erreur si déjà membre
                continue

            fm = FamilyMember(family_id=family.id, member_id=member_uuid)
            self._db.add(fm)

        await self._db.flush()
        await self._db.refresh(family)
        return await self._build_response(family)

    async def remove_member(
        self,
        family_id: str,
        member_id: str,
    ) -> FamilyResponse:
        family = await self._get_family_or_404(family_id)

        try:
            member_uuid = uuid.UUID(member_id)
        except ValueError as exc:
            raise BusinessRuleError(f"UUID membre invalide : {member_id}") from exc

        fm_result = await self._db.execute(
            select(FamilyMember).where(
                FamilyMember.family_id == family.id,
                FamilyMember.member_id == member_uuid,
            )
        )
        fm = fm_result.scalar_one_or_none()
        if not fm:
            raise NotFoundError("Membre dans cette famille", member_id)

        await self._db.delete(fm)
        await self._db.flush()
        await self._db.refresh(family)
        return await self._build_response(family)

    # ─────────────────────────────────────────────────────────────────────────
    # COTISATION FAMILIALE
    # ─────────────────────────────────────────────────────────────────────────

    async def add_family_contribution(  # noqa: C901
        self,
        data: FamilyContributionRequest,
        treasurer: Member,
    ) -> FamilyContributionResponse:
        """
        Enregistre une cotisation pour une famille, répartie uniquement
        entre les membres actifs qui n'ont PAS encore cotisé ce mois.

        Mois et année : déterminés par le serveur ; tout ``contribution_month``
        ou ``contribution_year`` envoyé par le client est ignoré.

        Algorithme :
          1. Charge la famille et ses membres actifs
          2. Écarte les membres déjà confirmés pour le mois en cours ;
             si tous ont cotisé → 409
          3. Répartit ``total_amount`` entre les membres éligibles ; le
             reste (centimes) est ajouté aux premières transactions pour
             que la somme des transactions soit exactement égale au total
          4. Pour chaque membre éligible : crée Transaction + Contribution
          5. Met à jour la caisse (un seul total_amount ajouté)
          6. Envoie une notification broadcast spécifique famille
        """
        await ensure_dues(self._db)
        now = datetime.now(UTC)
        # Mois/année serveur — on IGNORE ce que le client a envoyé.
        month = now.month
        year = now.year

        # ── 1. Charge la famille + membres actifs ───────────────────────────
        family = await self._get_family_or_404(data.family_id)

        fm_result = await self._db.execute(
            select(FamilyMember)
            .options(selectinload(FamilyMember.member))
            .where(FamilyMember.family_id == family.id)
        )
        family_members = fm_result.scalars().all()

        # Filtre uniquement les membres actifs
        active_members = [
            fm.member
            for fm in family_members
            if fm.member and fm.member.status == MemberStatus.ACTIVE
        ]

        if not active_members:
            raise BusinessRuleError(
                f"La famille '{family.name}' n'a aucun membre actif. "
                f"Ajoutez des membres actifs avant d'enregistrer une cotisation."
            )

        # ── 2. Verrou + garde : la caisse DOIT être initialisée ────────────
        # Pris AVANT la lecture des cotisations du mois : deux
        # cotisations familiales concurrentes pour la même famille sont
        # ainsi sérialisées — chaque appelant lit un état cohérent.
        treasury = await require_initialized_balance(self._db)

        # ── 3. Charge les contributions du mois pour cette famille ─────────
        # Lu APRÈS le verrou pour éviter toute course entre check et write.
        active_ids = [m.id for m in active_members]
        contribs_result = await self._db.execute(
            select(Contribution).where(
                Contribution.member_id.in_(active_ids),
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
            )
        )
        contribs_by_member = {c.member_id: c for c in contribs_result.scalars().all()}

        eligible_members: list[Member] = []
        skipped_results: list[dict] = []
        for member in active_members:
            existing = contribs_by_member.get(member.id)
            if existing and existing.status == ContributionStatus.CONFIRMED:
                skipped_results.append(
                    {
                        "member_id": str(member.id),
                        "member_name": member.full_name,
                        "amount": float(existing.amount) if existing.amount else 0.0,
                        "status": "already_confirmed",
                        "note": "Déjà confirmée ce mois",
                    }
                )
            else:
                eligible_members.append(member)

        # Refus APRÈS le verrou mais AVANT toute écriture : le rollback
        # de ``get_db`` relâchera le verrou sans effet de bord.
        if not eligible_members:
            raise ConflictError(
                f"Tous les membres actifs de la famille '{family.name}' "
                f"ont déjà cotisé pour {month:02d}/{year}."
            )

        eligible_count = len(eligible_members)

        # ── 4. Charge les paramètres de l'association ───────────────────────
        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        if not asso_settings:
            raise BusinessRuleError(
                "Les paramètres de l'association ne sont pas configurés. "
                "Contactez l'administrateur."
            )
        contribution_mode = asso_settings.contribution_mode

        # ── 5. Mode fixe : contrôle qualité préalable + calcul des montants.
        #    - un membre sans catégorie OU avec une dette fixe → refus
        #      tout-ou-rien en nommant le membre ;
        #    - montant par membre = montant de son échéance du mois en cours ;
        #    - total_amount optionnel ; s'il est fourni et différent de la
        #      somme calculée → refus.
        current_dues_result = await self._db.execute(
            select(ContributionDue).where(
                ContributionDue.member_id.in_([m.id for m in eligible_members]),
                ContributionDue.month == month,
                ContributionDue.year == year,
            )
        )
        current_dues_map: dict = {d.member_id: d for d in current_dues_result.scalars().all()}

        if contribution_mode == "fixed":
            # Membres sans catégorie → refus.
            for m in eligible_members:
                if m.category_id is None:
                    raise BusinessRuleError(
                        f"{m.full_name} n'a pas de catégorie : "
                        "classez-le avant d'enregistrer la cotisation familiale."
                    )
            # Membres avec dettes fixes → refus.
            for m in eligible_members:
                debts = await member_fixed_debts(self._db, member_id=m.id)
                if debts:
                    debt_desc = ", ".join(f"{d.month:02d}/{d.year}" for d in debts)
                    raise BusinessRuleError(
                        f"{m.full_name} a des arriérés à régler avant la cotisation "
                        f"familiale : {debt_desc}."
                    )

            per_member_amounts = []
            for m in eligible_members:
                due = current_dues_map.get(m.id)
                if due is None or due.expected_amount is None:
                    raise BusinessRuleError(
                        f"Aucun montant attendu pour {m.full_name} ce mois ({month:02d}/{year})."
                    )
                per_member_amounts.append(float(due.expected_amount))

            computed_total = round(sum(per_member_amounts), 2)
            if data.total_amount is not None:
                if round(float(data.total_amount), 2) != computed_total:
                    raise BusinessRuleError(
                        "Le montant total envoyé ne correspond pas à la somme des "
                        f"catégories ({computed_total:,.0f} FCFA attendu)."
                    )
            total_amount_effective = computed_total
        else:
            # Mode libre : total_amount obligatoire, réparti équitablement.
            if data.total_amount is None:
                raise BusinessRuleError(
                    "Le montant total est obligatoire en mode de cotisation libre."
                )
            total_cents = round(float(data.total_amount) * 100)
            base_cents, remainder = divmod(total_cents, eligible_count)
            per_member_cents = [
                base_cents + (1 if i < remainder else 0) for i in range(eligible_count)
            ]
            per_member_amounts = [c / 100.0 for c in per_member_cents]
            total_amount_effective = float(data.total_amount)

        running_balance = float(treasury.balance)

        # ── 6. Crée une Transaction + Contribution par membre éligible ─────
        # Toutes les lignes partagent le même ``batch_id`` : côté historique
        # groupé, une cotisation familiale = UNE opération du trésorier.
        family_batch_id = uuid.uuid4()
        contribution_results: list[dict] = []
        for member, amount in zip(eligible_members, per_member_amounts, strict=True):
            running_balance += amount

            tx = Transaction(
                amount=amount,
                balance_after=running_balance,
                member_id=member.id,
                performed_by=treasurer.id,
                status="confirmed",
                description=(
                    f"Cotisation familiale — {family.name} "
                    f"— {member.full_name} — {month:02d}/{year}"
                ),
                performed_at=now,
            )
            tx.type = "deposit"
            tx.kind = TransactionKind.FAMILY.value
            tx.batch_id = family_batch_id
            tx.family_name = family.name
            self._db.add(tx)
            await self._db.flush()

            due_for_member = current_dues_map.get(member.id)
            per_member_expected: float | None = (
                float(due_for_member.expected_amount)
                if (
                    due_for_member is not None
                    and due_for_member.expected_amount is not None
                    and contribution_mode == "fixed"
                )
                else None
            )

            existing = contribs_by_member.get(member.id)
            if existing is not None:
                existing.status = ContributionStatus.CONFIRMED
                existing.transaction_id = tx.id
                existing.amount = amount
                existing.expected_amount = per_member_expected
                existing.contribution_mode = contribution_mode
                existing.confirmed_at = now
                existing.recorded_at = now
                existing.recorded_by = treasurer.id
            else:
                contribution = Contribution(
                    member_id=member.id,
                    transaction_id=tx.id,
                    contribution_month=month,
                    contribution_year=year,
                    status=ContributionStatus.CONFIRMED,
                    amount=amount,
                    expected_amount=per_member_expected,
                    contribution_mode=contribution_mode,
                    declared_at=now,
                    confirmed_at=now,
                    recorded_at=now,
                    recorded_by=treasurer.id,
                )
                self._db.add(contribution)
                await self._db.flush()

            contribution_results.append(
                {
                    "member_id": str(member.id),
                    "member_name": member.full_name,
                    "amount": amount,
                    "status": "confirmed",
                    "note": None,
                }
            )

        contribution_results.extend(skipped_results)

        # ── 7. Met à jour le solde de la caisse (une seule fois) ───────────
        treasury.balance = running_balance

        # Montant moyen à afficher (purement indicatif ; la somme exacte
        # est déjà dans ``contributions[].amount``).
        amount_per_member = round(total_amount_effective / eligible_count, 2)

        # ── 8. Notification broadcast spécifique famille ───────────────────
        notification_service = NotificationService(self._db)
        await notification_service.send_family_contribution_broadcast(
            family_name=family.name,
            total_amount=total_amount_effective,
            triggered_by_id=str(treasurer.id),
        )

        return FamilyContributionResponse(
            family_id=str(family.id),
            family_name=family.name,
            total_amount=total_amount_effective,
            amount_per_member=amount_per_member,
            member_count=eligible_count,
            contribution_month=month,
            contribution_year=year,
            contributions=contribution_results,
            message=(
                f"Cotisation de la famille '{family.name}' enregistrée : "
                f"{total_amount_effective:,.0f} FCFA répartis entre "
                f"{eligible_count} membre(s) "
                f"(≈ {amount_per_member:,.0f} FCFA chacun) pour {month:02d}/{year}."
            ),
        )

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS PRIVÉS
    # ─────────────────────────────────────────────────────────────────────────

    async def _get_family_or_404(self, family_id: str) -> Family:
        try:
            fid = uuid.UUID(family_id)
        except ValueError as exc:
            raise NotFoundError("Famille", family_id) from exc

        result = await self._db.execute(
            select(Family)
            .options(selectinload(Family.family_members).selectinload(FamilyMember.member))
            .where(Family.id == fid)
        )
        family = result.scalar_one_or_none()
        if not family:
            raise NotFoundError("Famille", family_id)
        return family

    async def _build_response(self, family: Family) -> FamilyResponse:
        """Construit FamilyResponse avec les membres chargés."""
        # Charge le nom du créateur
        created_by_name: str | None = None
        if family.created_by:
            name_result = await self._db.execute(
                select(Member.full_name).where(Member.id == family.created_by)
            )
            created_by_name = name_result.scalar_one_or_none()

        # Charge les family_members si pas déjà chargés
        fm_result = await self._db.execute(
            select(FamilyMember)
            .options(selectinload(FamilyMember.member))
            .where(FamilyMember.family_id == family.id)
        )
        family_members = fm_result.scalars().all()

        members_data = [
            {
                "member_id": str(fm.member_id),
                "full_name": fm.member.full_name if fm.member else "Membre inconnu",
                "phone_number": fm.member.phone_number if fm.member else "",
                "added_at": fm.added_at.isoformat(),
            }
            for fm in family_members
        ]

        return FamilyResponse.from_model(family, members_data, created_by_name)
