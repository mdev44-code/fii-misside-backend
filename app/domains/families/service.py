from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domains.families.schemas import (
    AddFamilyMembersRequest,
    CreateFamilyRequest,
    FamilyContributionRequest,
    FamilyContributionResponse,
    FamilyResponse,
    UpdateFamilyRequest,
)
from app.domains.notifications.service import NotificationService
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    Family,
    FamilyMember,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus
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

    async def add_family_contribution(
        self,
        data: FamilyContributionRequest,
        treasurer: Member,
    ) -> FamilyContributionResponse:
        """
        Enregistre une cotisation pour tous les membres actifs d'une famille.

        Algorithme :
          1. Charge la famille et ses membres actifs
          2. Divise total_amount par le nombre de membres actifs
          3. Pour chaque membre : crée Transaction + Contribution
          4. Met à jour la caisse (un seul total_amount ajouté)
          5. Envoie une notification broadcast spécifique famille

        La division est entière (floor) et l'éventuel reste est ignoré
        pour rester simple (équitable au centime près selon les settings).
        """
        now = datetime.now(UTC)
        month = data.contribution_month or now.month
        year = data.contribution_year or now.year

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

        member_count = len(active_members)
        amount_per_member = round(data.total_amount / member_count, 2)

        # ── 2. Charge les paramètres de l'association ───────────────────────
        settings_result = await self._db.execute(select(AssociationSettings))
        settings = settings_result.scalar_one_or_none()
        if not settings:
            raise BusinessRuleError(
                "Les paramètres de l'association ne sont pas configurés. "
                "Contactez l'administrateur."
            )

        contribution_mode = settings.contribution_mode
        expected_amount: float | None = None
        if contribution_mode == "fixed" and settings.fixed_amount:
            expected_amount = float(settings.fixed_amount)

        # ── 3. Charge et met à jour la caisse ──────────────────────────────
        treasury_result = await self._db.execute(select(TreasuryBalance))
        treasury = treasury_result.scalar_one_or_none()
        if not treasury:
            raise BusinessRuleError(
                "La caisse n'est pas initialisée. "
                "Initialisez le solde avant d'enregistrer des cotisations."
            )

        current_balance = float(treasury.balance)
        new_balance = current_balance + data.total_amount

        # ── 4. Crée une Contribution par membre ────────────────────────────
        contribution_results = []

        for member in active_members:
            # Vérifie si déjà cotisé ce mois (ne pas dupliquer)
            existing_result = await self._db.execute(
                select(Contribution).where(
                    Contribution.member_id == member.id,
                    Contribution.contribution_month == month,
                    Contribution.contribution_year == year,
                )
            )
            existing = existing_result.scalar_one_or_none()

            if existing and existing.status == ContributionStatus.CONFIRMED:
                # Membre déjà cotisé ce mois → on le note mais on ne crée pas
                contribution_results.append(
                    {
                        "member_id": str(member.id),
                        "member_name": member.full_name,
                        "amount": (
                            float(existing.amount) if existing.amount else amount_per_member
                        ),
                        "status": "already_confirmed",
                        "note": "Déjà confirmée ce mois",
                    }
                )
                continue

            # Crée la transaction individuelle
            tx = Transaction(
                amount=amount_per_member,
                balance_after=new_balance,  # sera recalculé ci-dessous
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
            self._db.add(tx)
            await self._db.flush()

            # Crée la cotisation
            contribution = Contribution(
                member_id=member.id,
                transaction_id=tx.id,
                contribution_month=month,
                contribution_year=year,
                status="confirmed",
                amount=amount_per_member,
                expected_amount=expected_amount,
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
                    "amount": amount_per_member,
                    "status": "confirmed",
                    "note": None,
                }
            )

        # ── 5. Met à jour le solde de la caisse (une seule fois) ───────────
        treasury.balance = new_balance

        # ── 6. Notification broadcast spécifique famille ───────────────────
        notification_service = NotificationService(self._db)
        await notification_service.send_family_contribution_broadcast(
            family_name=family.name,
            total_amount=data.total_amount,
            triggered_by_id=str(treasurer.id),
        )

        return FamilyContributionResponse(
            family_id=str(family.id),
            family_name=family.name,
            total_amount=data.total_amount,
            amount_per_member=amount_per_member,
            member_count=member_count,
            contribution_month=month,
            contribution_year=year,
            contributions=contribution_results,
            message=(
                f"Cotisation de la famille '{family.name}' enregistrée : "
                f"{data.total_amount:,.0f} FCFA répartis entre {member_count} membre(s) "
                f"({amount_per_member:,.0f} FCFA chacun) pour {month:02d}/{year}."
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
