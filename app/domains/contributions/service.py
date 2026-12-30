import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.domains.contributions.dues import (
    _month_index,
    ensure_dues,
    ensure_fixed_payment_allowed,
    fill_null_fixed_dues_for_member,
    refresh_all_current_fixed_dues,
    refresh_current_due_for_category,
    refresh_current_due_for_member,
)
from app.domains.contributions.schemas import (
    AssociationSettingsResponse,
    CategoryMemberSummary,
    CategoryResponse,
    ContributionResponse,
    ContributionStatusResponse,
    CreateCategoryRequest,
    DeclareContributionResponse,
    MonthDetailResponse,
    MonthlyReportResponse,
    MonthMemberDetail,
    MonthsListResponse,
    MonthSummaryResponse,
    MyMonthEntry,
    MyMonthsResponse,
    SetCategoryMembersRequest,
    TreasurerAddContributionRequest,
    UnclassifiedMembersResponse,
    UpdateAssociationSettingsRequest,
    UpdateCategoryRequest,
)
from app.domains.treasury.service import require_initialized_balance
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionCategory,
    ContributionDue,
    Member,
    Transaction,
)
from app.shared.enums import ContributionStatus, MemberStatus, TransactionKind
from app.shared.exceptions import BusinessRuleError, ConflictError, NotFoundError


class ContributionService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ─────────────────────────────────────────────────────────────────────────
    # SETTINGS DE L'ASSOCIATION
    # ─────────────────────────────────────────────────────────────────────────

    async def _get_or_create_settings(self) -> AssociationSettings:
        result = await self._db.execute(select(AssociationSettings))
        asso_settings = result.scalar_one_or_none()

        if not asso_settings:
            asso_settings = AssociationSettings(
                contribution_mode=settings.contribution_mode,
                fixed_amount=(
                    settings.contribution_fixed_amount
                    if settings.contribution_mode == "fixed"
                    else None
                ),
                currency="XOF",
            )
            self._db.add(asso_settings)
            await self._db.flush()

        return asso_settings

    async def get_settings(self) -> AssociationSettingsResponse:
        asso_settings = await self._get_or_create_settings()

        updated_by_name = None
        if asso_settings.updated_by:
            result = await self._db.execute(
                select(Member.full_name).where(Member.id == asso_settings.updated_by)
            )
            updated_by_name = result.scalar_one_or_none()

        return AssociationSettingsResponse(
            contribution_mode=asso_settings.contribution_mode,
            fixed_amount=(
                float(asso_settings.fixed_amount) if asso_settings.fixed_amount else None
            ),
            currency=asso_settings.currency,
            updated_at=(asso_settings.updated_at.isoformat() if asso_settings.updated_at else None),
            updated_by_name=updated_by_name,
        )

    async def update_settings(
        self,
        data: UpdateAssociationSettingsRequest,
        updated_by: Member,
    ) -> AssociationSettingsResponse:
        # Toute lecture / modification est précédée d'un rattrapage des
        # échéances : on garantit un état cohérent avant la décision.
        await ensure_dues(self._db)

        asso_settings = await self._get_or_create_settings()
        old_mode = asso_settings.contribution_mode

        # Passage free -> fixed : exige au moins une catégorie.
        if data.contribution_mode == "fixed" and old_mode != "fixed":
            cat_result = await self._db.execute(select(func.count(ContributionCategory.id)))
            if (cat_result.scalar_one() or 0) == 0:
                raise BusinessRuleError(
                    "Impossible de passer en mode fixe : créez au moins une catégorie."
                )

        asso_settings.contribution_mode = data.contribution_mode
        # ``fixed_amount`` historique ignoré — on conserve la valeur reçue
        # pour ne pas casser l'ancien front, mais la vérité tarifaire est
        # désormais dans les catégories et les échéances.
        if data.fixed_amount is not None:
            asso_settings.fixed_amount = data.fixed_amount
        asso_settings.updated_by = updated_by.id
        asso_settings.updated_at = datetime.now(UTC)

        now = datetime.now(UTC)
        if data.contribution_mode == "fixed" and old_mode != "fixed":
            asso_settings.fixed_mode_started_at = now
            await self._db.flush()
            # Chiffre l'échéance impayée du mois en cours.
            await refresh_all_current_fixed_dues(self._db)
        elif data.contribution_mode == "free" and old_mode == "fixed":
            asso_settings.fixed_mode_started_at = None
            await self._db.flush()
            # Remet en free les échéances impayées du mois en cours.
            await refresh_all_current_fixed_dues(self._db)

        return await self.get_settings()

    # ─────────────────────────────────────────────────────────────────────────
    # DÉCLARATION DE COTISATION
    # ─────────────────────────────────────────────────────────────────────────

    async def declare_contribution(
        self,
        member: Member,
    ) -> DeclareContributionResponse:
        """
        Le membre déclare qu'il a envoyé sa cotisation Wave.

        En mode fixe, le montant à envoyer vient de l'échéance du mois
        en cours (``ContributionDue``). Côté client, la valeur est
        indicative : seule l'écriture par le comptable fait foi.
        """
        await ensure_dues(self._db)
        now = datetime.now(UTC)
        asso_settings = await self._get_or_create_settings()

        # Montant attendu : échéance du mois en cours.
        due_result = await self._db.execute(
            select(ContributionDue).where(
                ContributionDue.member_id == member.id,
                ContributionDue.month == now.month,
                ContributionDue.year == now.year,
            )
        )
        due = due_result.scalar_one_or_none()
        amount_to_send: float | None = None
        if due is not None and due.mode == "fixed" and due.expected_amount is not None:
            amount_to_send = float(due.expected_amount)

        # Cherche une contribution existante ce mois.
        result = await self._db.execute(
            select(Contribution).where(
                Contribution.member_id == member.id,
                Contribution.contribution_month == now.month,
                Contribution.contribution_year == now.year,
            )
        )
        existing = result.scalar_one_or_none()

        if existing and existing.status == ContributionStatus.CONFIRMED:
            return DeclareContributionResponse(
                contribution_id=str(existing.id),
                status=existing.status,
                wave_number=settings.wave_treasurer_number,
                amount_to_send=amount_to_send,
                contribution_mode=asso_settings.contribution_mode,
                message="Votre cotisation de ce mois est déjà confirmée. Merci !",
            )

        if existing and existing.status == ContributionStatus.DECLARED:
            return DeclareContributionResponse(
                contribution_id=str(existing.id),
                status=existing.status,
                wave_number=settings.wave_treasurer_number,
                amount_to_send=amount_to_send,
                contribution_mode=asso_settings.contribution_mode,
                message=("Votre déclaration est en attente de confirmation par le comptable."),
            )

        contribution = Contribution(
            member_id=member.id,
            contribution_month=now.month,
            contribution_year=now.year,
            status=ContributionStatus.DECLARED,
            contribution_mode=asso_settings.contribution_mode,
            declared_at=now,
        )
        self._db.add(contribution)
        await self._db.flush()

        if amount_to_send is not None:
            message = (
                f"Envoyez {amount_to_send:,.0f} FCFA via Wave au "
                f"{settings.wave_treasurer_number}, "
                f"puis informez le comptable pour confirmation."
            )
        else:
            message = (
                f"Envoyez votre cotisation via Wave au "
                f"{settings.wave_treasurer_number}, "
                f"puis informez le comptable du montant envoyé."
            )

        return DeclareContributionResponse(
            contribution_id=str(contribution.id),
            status=contribution.status,
            wave_number=settings.wave_treasurer_number,
            amount_to_send=amount_to_send,
            contribution_mode=asso_settings.contribution_mode,
            message=message,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # RAPPORT MENSUEL
    # ─────────────────────────────────────────────────────────────────────────

    async def get_monthly_report(
        self,
        month: int,
        year: int,
    ) -> MonthlyReportResponse:
        """
        Rapport complet des cotisations pour un mois donné.

        Charge tous les membres actifs et leur statut de cotisation.
        Calcule les statistiques globales (combien ont payé, total collecté...).
        """
        asso_settings = await self._get_or_create_settings()

        # Charge tous les membres actifs
        members_result = await self._db.execute(
            select(Member).where(Member.status == MemberStatus.ACTIVE).order_by(Member.full_name)
        )
        members = members_result.scalars().all()

        # Charge toutes les contributions du mois en une seule requête
        # (évite N+1 queries — une requête pour tous, pas une par membre)
        contribs_result = await self._db.execute(
            select(Contribution).where(
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
            )
        )
        # Indexe par member_id pour un accès O(1)
        contribs_by_member = {c.member_id: c for c in contribs_result.scalars().all()}

        # Construit la liste de statuts
        member_statuses = []
        total_collected = 0.0

        for m in members:
            contrib = contribs_by_member.get(m.id)

            if contrib:
                status = contrib.status
                amount = float(contrib.amount) if contrib.amount else None
                expected = float(contrib.expected_amount) if contrib.expected_amount else None
                mode = contrib.contribution_mode
                declared_at = contrib.declared_at.isoformat() if contrib.declared_at else None
                confirmed_at = contrib.confirmed_at.isoformat() if contrib.confirmed_at else None
                is_complete = contrib.is_complete
                if status == ContributionStatus.CONFIRMED and amount:
                    total_collected += amount
            else:
                status = ContributionStatus.PENDING
                amount = None
                expected = (
                    float(asso_settings.fixed_amount)
                    if asso_settings.contribution_mode == "fixed" and asso_settings.fixed_amount
                    else None
                )
                mode = asso_settings.contribution_mode
                declared_at = None
                confirmed_at = None
                is_complete = False

            member_statuses.append(
                ContributionStatusResponse(
                    member_id=str(m.id),
                    full_name=m.full_name,
                    phone_number=m.phone_number,
                    status=status,
                    amount=amount,
                    expected_amount=expected,
                    contribution_mode=mode,
                    declared_at=declared_at,
                    confirmed_at=confirmed_at,
                    is_complete=is_complete,
                )
            )

        # Calcule les statistiques
        confirmed = sum(1 for s in member_statuses if s.status == ContributionStatus.CONFIRMED)
        declared = sum(1 for s in member_statuses if s.status == ContributionStatus.DECLARED)
        pending = sum(1 for s in member_statuses if s.status == ContributionStatus.PENDING)
        late = sum(1 for s in member_statuses if s.status == ContributionStatus.LATE)

        return MonthlyReportResponse(
            month=month,
            year=year,
            contribution_mode=asso_settings.contribution_mode,
            fixed_amount=(
                float(asso_settings.fixed_amount) if asso_settings.fixed_amount else None
            ),
            members=member_statuses,
            total_members=len(members),
            confirmed_count=confirmed,
            declared_count=declared,
            pending_count=pending,
            late_count=late,
            total_collected=total_collected,
        )

    async def get_members_without_contribution(
        self,
        month: int,
        year: int,
    ) -> list[Member]:

        # IDs des membres qui ont déjà cotisé ce mois
        confirmed_ids_subquery = (
            select(Contribution.member_id)
            .where(
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
                Contribution.status == ContributionStatus.CONFIRMED,
            )
            .scalar_subquery()
        )

        # Membres actifs qui ne sont PAS dans la sous-requête
        result = await self._db.execute(
            select(Member).where(
                Member.status == MemberStatus.ACTIVE,
                Member.id.not_in(confirmed_ids_subquery),
            )
        )
        return list(result.scalars().all())

    async def add_contribution_by_treasurer(
        self,
        data: TreasurerAddContributionRequest,
        treasurer: Member,
    ) -> ContributionResponse:
        await ensure_dues(self._db)
        now = datetime.now(UTC)

        # Mois et année : TOUJOURS déterminés par le serveur. Tout
        # ``contribution_month``/``contribution_year`` envoyé par le
        # client est ignoré — la cotisation porte sur le mois en cours.
        month = now.month
        year = now.year

        # ── 1. Charge le membre ─────────────────────────────────────────────
        member_result = await self._db.execute(select(Member).where(Member.id == data.member_id))
        target_member = member_result.scalar_one_or_none()
        if not target_member:
            raise NotFoundError("Membre introuvable")

        # ── 2. Charge les settings ──────────────────────────────────────────
        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        if not asso_settings:
            raise BusinessRuleError(
                "Les paramètres de l'association ne sont pas configurés. "
                "Contactez l'administrateur."
            )

        contribution_mode = asso_settings.contribution_mode  # "free" ou "fixed"

        # ── 3. Détermine le montant selon le mode ───────────────────────────
        if contribution_mode == "free":
            if data.amount is None:
                raise BusinessRuleError("Le montant est obligatoire en mode de cotisation libre")
            amount = data.amount
            expected_amount = None
        else:
            # Mode fixed : le montant vient de l'échéance du mois, pas du
            # client — on ne passe donc PAS ``client_amount`` au helper
            # partagé (pas de comparaison d'égalité, à la différence du
            # chemin ``confirm_deposit``).
            expected_amount, _due = await ensure_fixed_payment_allowed(
                self._db,
                member=target_member,
                month=month,
                year=year,
            )
            amount = expected_amount

        # ── 4. Verrou + garde : la caisse DOIT être initialisée ────────────
        # On prend le verrou ``FOR UPDATE`` AVANT de lire la cotisation
        # du mois : deux comptables qui enregistrent le même membre en
        # même temps sont ainsi sérialisés.
        treasury = await require_initialized_balance(self._db)

        # ── 5. Cherche une cotisation existante pour ce membre et ce mois ──
        existing_result = await self._db.execute(
            select(Contribution).where(
                Contribution.member_id == data.member_id,
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
            )
        )
        existing = existing_result.scalar_one_or_none()

        # Déjà confirmée → 409 (une seule cotisation confirmée par mois).
        # Déclarée / pending → on la confirme au lieu de refuser.
        # Le refus est émis APRÈS avoir pris le verrou mais AVANT toute
        # mutation : aucun ``add``/``flush`` n'a eu lieu, et le rollback
        # effectué par ``get_db`` relâche le verrou sans effet de bord.
        if existing and existing.status == ContributionStatus.CONFIRMED:
            raise ConflictError(f"{target_member.full_name} a déjà cotisé pour {month:02d}/{year}.")

        new_balance = float(treasury.balance) + amount

        # ── 6. Crée la transaction ──────────────────────────────────────────
        transaction = Transaction(
            amount=amount,
            balance_after=new_balance,
            member_id=target_member.id,
            performed_by=treasurer.id,
            status="confirmed",
            description=(f"Cotisation {target_member.full_name} — {month:02d}/{year}"),
            performed_at=now,
        )
        transaction.type = "deposit"
        transaction.kind = TransactionKind.DEPOSIT.value
        transaction.batch_id = uuid.uuid4()
        self._db.add(transaction)
        await self._db.flush()  # Génère transaction.id

        # ── 7. Confirme ou crée la cotisation ───────────────────────────────
        if existing is not None:
            existing.status = ContributionStatus.CONFIRMED
            existing.transaction_id = transaction.id
            existing.amount = amount
            existing.expected_amount = expected_amount
            existing.contribution_mode = contribution_mode
            existing.confirmed_at = now
            existing.recorded_at = now
            existing.recorded_by = treasurer.id
            contribution = existing
        else:
            contribution = Contribution(
                member_id=target_member.id,
                transaction_id=transaction.id,
                contribution_month=month,
                contribution_year=year,
                status=ContributionStatus.CONFIRMED,
                amount=amount,
                expected_amount=expected_amount,
                contribution_mode=contribution_mode,
                declared_at=now,  # Déclaré et confirmé en même temps
                confirmed_at=now,  # Immédiatement confirmé
                recorded_at=now,  # Horodatage exact d'enregistrement
                recorded_by=treasurer.id,
            )
            self._db.add(contribution)

        # ── 8. Met à jour le solde de la caisse ─────────────────────────────
        treasury.balance = new_balance

        await self._db.flush()

        return ContributionResponse.from_model(
            contribution,
            member_name=target_member.full_name,
            recorded_by_name=treasurer.full_name,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # LIST CONTRIBUTIONS — Historique
    # ─────────────────────────────────────────────────────────────────────────

    async def list_contributions(
        self,
        member_id: str | None = None,
        month: int | None = None,
        year: int | None = None,
    ) -> list[ContributionResponse]:
        """
        Liste les cotisations avec filtres optionnels.
        Chargement des noms de membre et comptable via jointures.
        """
        from sqlalchemy.orm import joinedload

        query = select(Contribution).options(
            joinedload(Contribution.member),
            joinedload(Contribution.recorder),
        )

        if member_id:
            query = query.where(Contribution.member_id == member_id)
        if month:
            query = query.where(Contribution.contribution_month == month)
        if year:
            query = query.where(Contribution.contribution_year == year)

        query = query.order_by(
            Contribution.contribution_year.desc(),
            Contribution.contribution_month.desc(),
        )

        result = await self._db.execute(query)
        contributions = result.unique().scalars().all()

        return [
            ContributionResponse.from_model(
                c,
                member_name=c.member.full_name if c.member else "",
                recorded_by_name=c.recorder.full_name if c.recorder else None,
            )
            for c in contributions
        ]

    # ─────────────────────────────────────────────────────────────────────────
    # GET MY CONTRIBUTIONS — Cotisations du membre connecté
    # ─────────────────────────────────────────────────────────────────────────

    async def get_my_contributions(self, member: Member) -> list[ContributionResponse]:
        return await self.list_contributions(member_id=str(member.id))

    # ─────────────────────────────────────────────────────────────────────────
    # CATÉGORIES
    # ─────────────────────────────────────────────────────────────────────────

    async def list_categories(self) -> list[CategoryResponse]:
        """Liste des catégories avec leurs membres (évite N+1 via selectinload)."""
        result = await self._db.execute(
            select(ContributionCategory)
            .options(selectinload(ContributionCategory.members))
            .order_by(ContributionCategory.name)
        )
        categories = result.scalars().all()
        return [self._category_to_response(c) for c in categories]

    def _category_to_response(self, cat: ContributionCategory) -> CategoryResponse:
        members = sorted(
            [m for m in cat.members if m.status == MemberStatus.ACTIVE],
            key=lambda m: m.full_name,
        )
        return CategoryResponse(
            id=str(cat.id),
            name=cat.name,
            amount=float(cat.amount),
            members=[
                CategoryMemberSummary(
                    member_id=str(m.id),
                    full_name=m.full_name,
                    phone_number=m.phone_number,
                )
                for m in members
            ],
            created_at=cat.created_at.isoformat(),
            updated_at=cat.updated_at.isoformat(),
        )

    async def create_category(self, data: CreateCategoryRequest) -> CategoryResponse:
        existing_result = await self._db.execute(
            select(ContributionCategory).where(ContributionCategory.name.ilike(data.name))
        )
        if existing_result.scalar_one_or_none():
            raise ConflictError(f"Une catégorie nommée '{data.name}' existe déjà.")
        cat = ContributionCategory(name=data.name, amount=data.amount)
        self._db.add(cat)
        await self._db.flush()
        await self._db.refresh(cat)
        return CategoryResponse(
            id=str(cat.id),
            name=cat.name,
            amount=float(cat.amount),
            members=[],
            created_at=cat.created_at.isoformat(),
            updated_at=cat.updated_at.isoformat(),
        )

    async def update_category(
        self,
        category_id: str,
        data: UpdateCategoryRequest,
    ) -> CategoryResponse:
        await ensure_dues(self._db)
        cat = await self._get_category_or_404(category_id)

        if data.name is not None and data.name.lower() != cat.name.lower():
            existing_result = await self._db.execute(
                select(ContributionCategory).where(
                    ContributionCategory.name.ilike(data.name),
                    ContributionCategory.id != cat.id,
                )
            )
            if existing_result.scalar_one_or_none():
                raise ConflictError(f"Une catégorie nommée '{data.name}' existe déjà.")
            cat.name = data.name

        amount_changed = False
        if data.amount is not None and float(data.amount) != float(cat.amount):
            cat.amount = data.amount
            amount_changed = True

        await self._db.flush()
        if amount_changed:
            await refresh_current_due_for_category(self._db, category_id=cat.id)

        # Recharge avec membres.
        result = await self._db.execute(
            select(ContributionCategory)
            .options(selectinload(ContributionCategory.members))
            .where(ContributionCategory.id == cat.id)
        )
        cat_full = result.scalar_one()
        return self._category_to_response(cat_full)

    async def delete_category(self, category_id: str) -> None:
        """Supprime une catégorie.

        Seuls les membres **actifs** bloquent la suppression. Les membres
        inactifs, suspendus ou en attente sont détachés automatiquement
        (``category_id = NULL``) juste avant la suppression : ils ne
        génèrent plus de cotisation et ne valent pas la peine de garder
        la catégorie en vie. La FK ``ondelete='RESTRICT'`` empêche alors
        toute suppression accidentelle tant qu'un actif reste rattaché.
        """
        cat = await self._get_category_or_404(category_id)

        active_count_result = await self._db.execute(
            select(func.count(Member.id)).where(
                Member.category_id == cat.id,
                Member.status == MemberStatus.ACTIVE,
            )
        )
        active_count = active_count_result.scalar_one() or 0
        if active_count > 0:
            raise ConflictError(
                "Impossible de supprimer cette catégorie : "
                f"{active_count} membre(s) actif(s) y sont encore rattaché(s)."
            )

        # Détache les membres non-actifs restants pour libérer la FK.
        inactive_members_result = await self._db.execute(
            select(Member).where(
                Member.category_id == cat.id,
                Member.status != MemberStatus.ACTIVE,
            )
        )
        for m in inactive_members_result.scalars().all():
            m.category_id = None
        await self._db.flush()

        await self._db.delete(cat)
        await self._db.flush()

    async def set_category_members(
        self,
        category_id: str,
        data: SetCategoryMembersRequest,
    ) -> CategoryResponse:
        """Déplace les membres cités vers la catégorie et met à jour les
        échéances du mois en cours pour chaque membre impacté."""
        await ensure_dues(self._db)
        cat = await self._get_category_or_404(category_id)

        try:
            member_uuids = [uuid.UUID(mid) for mid in data.member_ids]
        except ValueError as exc:
            raise BusinessRuleError(f"Identifiant de membre invalide : {exc}") from exc

        members_result = await self._db.execute(select(Member).where(Member.id.in_(member_uuids)))
        members = {m.id: m for m in members_result.scalars().all()}
        for mid in member_uuids:
            if mid not in members:
                raise NotFoundError("Membre", str(mid))

        for mid in member_uuids:
            members[mid].category_id = cat.id

        await self._db.flush()

        for mid in member_uuids:
            await refresh_current_due_for_member(self._db, member_id=mid)
            await fill_null_fixed_dues_for_member(self._db, member_id=mid)

        # Recharge avec membres.
        result = await self._db.execute(
            select(ContributionCategory)
            .options(selectinload(ContributionCategory.members))
            .where(ContributionCategory.id == cat.id)
        )
        cat_full = result.scalar_one()
        return self._category_to_response(cat_full)

    async def remove_member_from_category(
        self,
        category_id: str,
        member_id: str,
    ) -> CategoryResponse:
        """Retire un membre d'une catégorie (le laisse non classé)."""
        await ensure_dues(self._db)
        cat = await self._get_category_or_404(category_id)
        try:
            mid = uuid.UUID(member_id)
        except ValueError as exc:
            raise NotFoundError("Membre", member_id) from exc
        member_result = await self._db.execute(select(Member).where(Member.id == mid))
        member = member_result.scalar_one_or_none()
        if member is None:
            raise NotFoundError("Membre", member_id)
        if member.category_id != cat.id:
            raise NotFoundError("Membre dans cette catégorie", member_id)
        member.category_id = None
        await self._db.flush()
        await refresh_current_due_for_member(self._db, member_id=mid)

        result = await self._db.execute(
            select(ContributionCategory)
            .options(selectinload(ContributionCategory.members))
            .where(ContributionCategory.id == cat.id)
        )
        cat_full = result.scalar_one()
        return self._category_to_response(cat_full)

    async def _get_category_or_404(self, category_id: str) -> ContributionCategory:
        try:
            cid = uuid.UUID(category_id)
        except ValueError as exc:
            raise NotFoundError("Catégorie", category_id) from exc
        result = await self._db.execute(
            select(ContributionCategory).where(ContributionCategory.id == cid)
        )
        cat = result.scalar_one_or_none()
        if cat is None:
            raise NotFoundError("Catégorie", category_id)
        return cat

    async def list_unclassified_members(self) -> UnclassifiedMembersResponse:
        result = await self._db.execute(
            select(Member)
            .where(
                Member.status == MemberStatus.ACTIVE,
                Member.category_id.is_(None),
            )
            .order_by(Member.full_name)
        )
        members = result.scalars().all()
        return UnclassifiedMembersResponse(
            members=[
                CategoryMemberSummary(
                    member_id=str(m.id),
                    full_name=m.full_name,
                    phone_number=m.phone_number,
                )
                for m in members
            ]
        )

    # ─────────────────────────────────────────────────────────────────────────
    # MOIS
    # ─────────────────────────────────────────────────────────────────────────

    async def list_months(self) -> MonthsListResponse:
        """Liste des mois (plus récent au plus ancien) avec paid_count,
        total_count, collected, expected (null en free) et is_current.

        Pas de N+1 : une seule requête agrégée par métrique.
        """
        await ensure_dues(self._db)
        now = datetime.now(UTC)

        # Mois distincts à partir des échéances.
        months_rows = await self._db.execute(
            select(ContributionDue.year, ContributionDue.month, ContributionDue.mode).distinct()
        )
        months_meta: dict[tuple[int, int], str] = {}
        for y, m, mode in months_rows.all():
            # Si deux lignes ont des modes différents (ne devrait pas),
            # on privilégie ``fixed`` qui est plus restrictif.
            cur = months_meta.get((y, m))
            if cur == "fixed":
                continue
            months_meta[(y, m)] = mode

        # Mois en cours : son mode vient du réglage courant de l'association,
        # pas des échéances. Sinon, après un retour fixed → free, les lignes
        # déjà payées gardent ``mode="fixed"`` et feraient apparaître un
        # attendu fantôme pour le mois en cours.
        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        current_mode = asso_settings.contribution_mode if asso_settings else "free"
        current_key = (now.year, now.month)
        if current_key in months_meta:
            months_meta[current_key] = current_mode

        # Comptes par mois (total_count = nb d'échéances générées).
        total_counts_rows = await self._db.execute(
            select(
                ContributionDue.year,
                ContributionDue.month,
                func.count(ContributionDue.id),
            ).group_by(ContributionDue.year, ContributionDue.month)
        )
        total_counts: dict[tuple[int, int], int] = {
            (y, m): int(c) for y, m, c in total_counts_rows.all()
        }

        # paid_count + collected par mois (cotisations CONFIRMED).
        paid_rows = await self._db.execute(
            select(
                Contribution.contribution_year,
                Contribution.contribution_month,
                func.count(Contribution.id),
                func.coalesce(func.sum(Contribution.amount), 0),
            )
            .where(Contribution.status == ContributionStatus.CONFIRMED)
            .group_by(Contribution.contribution_year, Contribution.contribution_month)
        )
        paid_counts: dict[tuple[int, int], tuple[int, float]] = {
            (y, m): (int(c), float(s or 0)) for y, m, c, s in paid_rows.all()
        }

        # Attendu : somme des expected_amount du mois (NULL si tous NULL).
        expected_rows = await self._db.execute(
            select(
                ContributionDue.year,
                ContributionDue.month,
                func.sum(ContributionDue.expected_amount),
                func.count(ContributionDue.expected_amount),
            ).group_by(ContributionDue.year, ContributionDue.month)
        )
        expected_by_month: dict[tuple[int, int], float | None] = {}
        for y, m, s, non_null_count in expected_rows.all():
            expected_by_month[(y, m)] = (
                float(s) if non_null_count and int(non_null_count) > 0 else None
            )

        items: list[MonthSummaryResponse] = []
        for (y, m), mode in months_meta.items():
            total = total_counts.get((y, m), 0)
            paid_count, collected = paid_counts.get((y, m), (0, 0.0))
            expected_sum = expected_by_month.get((y, m)) if mode == "fixed" else None
            items.append(
                MonthSummaryResponse(
                    month=m,
                    year=y,
                    paid_count=paid_count,
                    total_count=total,
                    collected=collected,
                    expected=expected_sum,
                    is_current=((y, m) == current_key),
                )
            )

        items.sort(key=lambda it: _month_index(it.year, it.month), reverse=True)
        return MonthsListResponse(months=items)

    async def get_month_detail(self, year: int, month: int) -> MonthDetailResponse:
        """Détail d'un mois : pour chaque membre, catégorie, attendu,
        payé, statut et ``paid_late``.
        """
        await ensure_dues(self._db)
        now = datetime.now(UTC)
        is_current = (year, month) == (now.year, now.month)

        # Charge toutes les échéances du mois avec leur membre.
        dues_result = await self._db.execute(
            select(ContributionDue, Member)
            .join(Member, Member.id == ContributionDue.member_id)
            .where(ContributionDue.month == month, ContributionDue.year == year)
            .order_by(Member.full_name)
        )
        rows = dues_result.all()
        member_ids = [m.id for _, m in rows]

        # Cotisations CONFIRMED pour ces membres sur ce mois.
        contribs_map: dict[uuid.UUID, Contribution] = {}
        if member_ids:
            contribs_result = await self._db.execute(
                select(Contribution).where(
                    Contribution.member_id.in_(member_ids),
                    Contribution.contribution_month == month,
                    Contribution.contribution_year == year,
                )
            )
            for c in contribs_result.scalars().all():
                contribs_map[c.member_id] = c

        members: list[MonthMemberDetail] = []
        collected = 0.0
        expected_total = 0.0
        expected_has_value = False
        paid_count = 0

        # Mode du mois : même règle que ``list_months``. Pour le mois en
        # cours, on prend le réglage courant de l'association (après un
        # retour fixed → free, les lignes déjà payées gardent mode="fixed"
        # en base — c'est l'ancienne première ligne qui faisait fuiter un
        # attendu fantôme). Pour un mois passé, ``fixed`` dès qu'au moins
        # une échéance est en fixed.
        if is_current:
            settings_result = await self._db.execute(select(AssociationSettings))
            asso_settings = settings_result.scalar_one_or_none()
            month_mode = asso_settings.contribution_mode if asso_settings else "free"
        else:
            month_mode = "fixed" if any(due.mode == "fixed" for due, _ in rows) else "free"

        for due, member in rows:
            contrib = contribs_map.get(member.id)
            # En free, aucun attendu / aucune catégorie n'est exposé —
            # on ne modifie pas la ligne ``contribution_dues`` en base.
            if month_mode == "fixed" and due.expected_amount is not None:
                member_expected: float | None = float(due.expected_amount)
                member_category_id: str | None = (
                    str(due.category_id) if due.category_id else None
                )
                member_category_name: str | None = due.category_name
                expected_total += member_expected
                expected_has_value = True
            else:
                member_expected = None
                member_category_id = None
                member_category_name = None

            status_str, paid_amount, paid_late, confirmed_at = _compute_month_status(
                contrib,
                year=year,
                month=month,
                is_current=is_current,
            )
            if status_str == "paid":
                if paid_amount is not None:
                    collected += paid_amount
                paid_count += 1

            members.append(
                MonthMemberDetail(
                    member_id=str(member.id),
                    full_name=member.full_name,
                    phone_number=member.phone_number,
                    category_id=member_category_id,
                    category_name=member_category_name,
                    expected_amount=member_expected,
                    paid_amount=paid_amount,
                    status=status_str,
                    paid_late=paid_late,
                    confirmed_at=confirmed_at,
                )
            )

        return MonthDetailResponse(
            month=month,
            year=year,
            mode=month_mode,
            is_current=is_current,
            members=members,
            paid_count=paid_count,
            total_count=len(members),
            collected=collected,
            expected=expected_total if expected_has_value else None,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # MES MOIS — vue personnelle du membre connecté
    # ─────────────────────────────────────────────────────────────────────────

    async def get_my_months(self, member: Member) -> MyMonthsResponse:
        """Retourne tous les mois du membre connecté, du plus récent au plus
        ancien, avec le statut (paid / pending / unpaid) calculé via
        ``_compute_month_status`` — même logique que ``get_month_detail``.

        Pas de N+1 : une requête pour les échéances, une pour les cotisations
        CONFIRMED, une pour le nom de catégorie actuel.
        """
        await ensure_dues(self._db)
        now = datetime.now(UTC)

        # Catégorie actuelle du membre (nom seulement — null si non classé).
        category_name: str | None = None
        if member.category_id is not None:
            cat_result = await self._db.execute(
                select(ContributionCategory.name).where(
                    ContributionCategory.id == member.category_id
                )
            )
            category_name = cat_result.scalar_one_or_none()

        # Toutes les échéances du membre.
        dues_result = await self._db.execute(
            select(ContributionDue).where(ContributionDue.member_id == member.id)
        )
        dues = list(dues_result.scalars().all())

        # Toutes les cotisations CONFIRMED du membre (indexées par (month, year)).
        contribs_result = await self._db.execute(
            select(Contribution).where(
                Contribution.member_id == member.id,
                Contribution.status == ContributionStatus.CONFIRMED,
            )
        )
        contribs_by_period: dict[tuple[int, int], Contribution] = {
            (c.contribution_month, c.contribution_year): c for c in contribs_result.scalars().all()
        }

        current_key = (now.month, now.year)
        entries: list[MyMonthEntry] = []
        for due in dues:
            is_current = (due.month, due.year) == current_key
            contrib = contribs_by_period.get((due.month, due.year))
            status_str, paid_amount, paid_late, _confirmed_at = _compute_month_status(
                contrib,
                year=due.year,
                month=due.month,
                is_current=is_current,
            )
            entries.append(
                MyMonthEntry(
                    month=due.month,
                    year=due.year,
                    mode=due.mode,
                    expected_amount=(
                        float(due.expected_amount) if due.expected_amount is not None else None
                    ),
                    paid_amount=paid_amount,
                    status=status_str,
                    paid_late=paid_late,
                    is_current=is_current,
                )
            )

        entries.sort(key=lambda e: _month_index(e.year, e.month), reverse=True)
        return MyMonthsResponse(category_name=category_name, months=entries)


def _compute_month_status(
    contrib: Contribution | None,
    *,
    year: int,
    month: int,
    is_current: bool,
) -> tuple[str, float | None, bool, str | None]:
    """Logique de statut d'un mois pour un membre donné.

    Mutualisée entre ``get_month_detail`` (vue trésorier) et
    ``get_my_months`` (vue personnelle du membre).

    Renvoie ``(status, paid_amount, paid_late, confirmed_at_iso)`` :
      - ``status`` : ``paid`` si cotisation CONFIRMED, sinon ``pending``
        pour le mois en cours et ``unpaid`` pour un mois passé ;
      - ``paid_late`` : vrai uniquement si la confirmation est postérieure
        à la fin du mois concerné.
    """
    if contrib is not None and contrib.status == ContributionStatus.CONFIRMED:
        end_of_month = _end_of_month_utc(year, month)
        paid_amount = float(contrib.amount) if contrib.amount is not None else None
        paid_late = contrib.confirmed_at is not None and contrib.confirmed_at > end_of_month
        confirmed_at = contrib.confirmed_at.isoformat() if contrib.confirmed_at else None
        return "paid", paid_amount, paid_late, confirmed_at
    return ("pending" if is_current else "unpaid"), None, False, None


def _end_of_month_utc(year: int, month: int) -> datetime:
    """Dernier instant du mois donné en UTC (fin exclusive = 1er du mois suivant)."""
    if month == 12:
        return datetime(year + 1, 1, 1, tzinfo=UTC)
    return datetime(year, month + 1, 1, tzinfo=UTC)
