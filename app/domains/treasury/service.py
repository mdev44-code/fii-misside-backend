import base64
import binascii
import json
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.contributions.dues import (
    ensure_dues,
    ensure_fixed_payment_allowed,
    member_fixed_debts,
)
from app.domains.notifications.service import NotificationService
from app.domains.treasury.schemas import (
    ArrearsListResponse,
    ArrearsMemberResponse,
    ArrearsMonth,
    ArrearsMonthTransactionResponse,
    ArrearsPaymentRequest,
    ArrearsPaymentResponse,
    BalanceResponse,
    ConfirmDepositRequest,
    EligibleFamilyResponse,
    EligibleResponse,
    ExpenseRequest,
    OperationDetailResponse,
    OperationLine,
    OperationMonth,
    OperationResponse,
    OperationsPage,
    TransactionResponse,
    TreasurySummaryResponse,
)
from app.infrastructure.database.models import (
    AssociationSettings,
    AuditLog,
    Contribution,
    ContributionDue,
    Family,
    FamilyMember,
    Member,
    Project,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import (
    AuditAction,
    ContributionStatus,
    MemberStatus,
    ProjectStatus,
    TransactionKind,
    TransactionStatus,
    TransactionType,
)
from app.shared.exceptions import (
    BusinessRuleError,
    ConflictError,
    NotFoundError,
    ValidationError,
)

# Statuts qui interdisent toute nouvelle dépense sur un projet
_TERMINAL_PROJECT_STATUSES = {
    ProjectStatus.COMPLETED,
    ProjectStatus.ABANDONED,
    ProjectStatus.CANCELLED,
}

# Labels lisibles pour les messages d'erreur
_STATUS_LABELS: dict[ProjectStatus, str] = {
    ProjectStatus.DRAFT: "Brouillon",
    ProjectStatus.IN_PROGRESS: "En cours",
    ProjectStatus.COMPLETED: "Terminé",
    ProjectStatus.SUSPENDED: "Suspendu",
    ProjectStatus.ABANDONED: "Abandonné",
    ProjectStatus.CANCELLED: "Annulé",
}


# Message unique pour tous les refus liés à une caisse non initialisée.
# Utilisé par la garde ``require_initialized_balance`` ci-dessous.
_UNINITIALIZED_MESSAGE = "Initialisez d'abord la caisse."


async def require_initialized_balance(db: AsyncSession) -> TreasuryBalance:
    """Charge la ligne de solde avec un verrou ``FOR UPDATE`` et exige l'init.

    Garde unique utilisée AVANT toute écriture qui touche à la caisse :
    confirmation d'un dépôt, enregistrement d'une dépense, création d'une
    cotisation par le comptable, cotisation familiale.

    - Verrouille la ligne ``treasury_balance`` (``SELECT ... FOR UPDATE``)
      pour sérialiser les mouvements concurrents sur le solde.
    - Refuse (``ConflictError`` → HTTP 409) si la table est vide ou si
      ``initialized_at`` est null : la caisse n'est pas initialisée.
    - Ne modifie rien : si le refus se déclenche, l'appelant n'a rien
      écrit — la session reste propre.

    Retourne la ligne ``TreasuryBalance`` verrouillée, prête à être
    lue puis mutée par l'appelant.
    """
    result = await db.execute(select(TreasuryBalance).with_for_update())
    balance = result.scalar_one_or_none()
    if balance is None or balance.initialized_at is None:
        raise ConflictError(_UNINITIALIZED_MESSAGE)
    return balance


class TreasuryService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS PRIVÉS — Balance
    # ─────────────────────────────────────────────────────────────────────────

    async def _get_or_create_balance(self) -> TreasuryBalance:
        result = await self._db.execute(select(TreasuryBalance))
        balance = result.scalar_one_or_none()

        if not balance:
            balance = TreasuryBalance(balance=0, initial_balance=0)
            self._db.add(balance)
            await self._db.flush()  # génère l'UUID sans committer

        return balance

    # ─────────────────────────────────────────────────────────────────────────
    # INITIALISATION
    # ─────────────────────────────────────────────────────────────────────────

    async def initialize_balance(
        self,
        initial_balance: float,
        treasurer: Member,
    ) -> BalanceResponse:
        """Initialise la caisse pour la première (et unique) fois.

        Verrouille la ligne de solde avec ``SELECT ... FOR UPDATE`` pour
        empêcher deux initialisations concurrentes. Si ``initialized_at``
        n'est pas null, lève ``ConflictError`` sans rien modifier ni
        journaliser : la caisse ne peut être initialisée qu'une seule fois.
        """
        # Verrou de ligne : empêche deux initialisations simultanées.
        result = await self._db.execute(select(TreasuryBalance).with_for_update())
        balance = result.scalar_one_or_none()

        if balance is None:
            balance = TreasuryBalance(balance=0, initial_balance=0)
            self._db.add(balance)
            await self._db.flush()  # génère l'UUID sans committer
        elif balance.initialized_at is not None:
            raise ConflictError("La caisse a déjà été initialisée")

        old_balance = float(balance.balance)
        balance.balance = initial_balance
        balance.initial_balance = initial_balance
        balance.initialized_by = treasurer.id
        balance.initialized_at = datetime.now(UTC)

        # Trace l'initialisation dans l'historique des transactions
        tx = Transaction(
            type=TransactionType.ADJUSTMENT,
            kind=TransactionKind.INIT,
            batch_id=uuid.uuid4(),
            amount=initial_balance,
            balance_after=initial_balance,
            performed_by=treasurer.id,
            status=TransactionStatus.CONFIRMED,
            description=f"Initialisation de la caisse : {initial_balance:,.0f} FCFA",
            performed_at=datetime.now(UTC),
        )
        self._db.add(tx)

        # Audit log avec ancien et nouveau solde
        log = AuditLog(
            member_id=treasurer.id,
            action=AuditAction.UPDATE,
            entity_type="treasury_balance",
            entity_id=balance.id,
            old_values={"balance": old_balance},
            new_values={"balance": initial_balance},
        )
        self._db.add(log)

        await self._db.flush()

        return BalanceResponse(
            balance=float(balance.balance),
            initial_balance=float(balance.initial_balance),
            initialized_at=balance.initialized_at.isoformat(),
            initialized_by_name=treasurer.full_name,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # DÉPÔT (confirmation cotisation)
    # ─────────────────────────────────────────────────────────────────────────

    async def confirm_deposit(
        self,
        data: ConfirmDepositRequest,
        treasurer: Member,
    ) -> TransactionResponse:
        # 1. Vérifie que le membre cotisant existe
        member_result = await self._db.execute(
            select(Member).where(Member.id == uuid.UUID(data.member_id))
        )
        member = member_result.scalar_one_or_none()
        if not member:
            raise NotFoundError("Membre", data.member_id)

        # 2. Mois et année : déterminés par le serveur — la cotisation
        # porte TOUJOURS sur le mois courant.
        now = datetime.now(UTC)
        month, year = now.month, now.year

        # Si un contribution_id est fourni, on valide son format maintenant
        # (avant toute I/O) pour signaler les erreurs client au plus tôt.
        contrib_uuid: uuid.UUID | None = None
        if data.contribution_id:
            try:
                contrib_uuid = uuid.UUID(data.contribution_id)
            except ValueError as exc:
                raise BusinessRuleError(
                    f"contribution_id invalide : {data.contribution_id}"
                ) from exc

        # 3. Rattrape les échéances, puis lit le mode courant.
        # En mode fixe, les mêmes règles que ``add_contribution_by_treasurer``
        # s'appliquent : catégorie obligatoire, pas de dette, échéance
        # du mois en cours chiffrée, montant client == échéance.
        # L'ordre (ensure_dues → settings → fixed checks → lock) est
        # calqué sur ``add_contribution_by_treasurer`` : les refus de mode
        # fixe tombent AVANT le verrou, donc sans écriture ni ligne verrouillée.
        await ensure_dues(self._db)

        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        contribution_mode = asso_settings.contribution_mode if asso_settings else "free"
        expected_amount: float | None = None
        if contribution_mode == "fixed":
            expected_amount, _due = await ensure_fixed_payment_allowed(
                self._db,
                member=member,
                month=month,
                year=year,
                client_amount=data.amount,
            )

        # 4. Verrou + garde : la caisse DOIT être initialisée. On prend
        # le verrou ``FOR UPDATE`` AVANT de lire les cotisations du mois
        # afin de sérialiser les requêtes concurrentes : deux comptables
        # qui confirment en même temps un dépôt pour le même membre ne
        # peuvent plus se faufiler entre le check et l'écriture.
        balance = await require_initialized_balance(self._db)

        # 5. Charge la cotisation du mois APRÈS le verrou.
        existing_contrib: Contribution | None = None
        if contrib_uuid is not None:
            contrib_result = await self._db.execute(
                select(Contribution).where(Contribution.id == contrib_uuid)
            )
            existing_contrib = contrib_result.scalar_one_or_none()
            if not existing_contrib:
                raise NotFoundError("Cotisation", data.contribution_id)
            if existing_contrib.member_id != uuid.UUID(data.member_id):
                raise BusinessRuleError("La cotisation ne correspond pas à ce membre.")
            if (
                existing_contrib.contribution_month != month
                or existing_contrib.contribution_year != year
            ):
                raise BusinessRuleError("La cotisation ne correspond pas au mois en cours.")
        else:
            existing_result = await self._db.execute(
                select(Contribution).where(
                    Contribution.member_id == uuid.UUID(data.member_id),
                    Contribution.contribution_month == month,
                    Contribution.contribution_year == year,
                )
            )
            existing_contrib = existing_result.scalar_one_or_none()

        # 6. Une seule cotisation confirmée par membre et par mois :
        # le refus laisse la base intacte (aucun ``add``/``flush`` n'a eu
        # lieu entre le verrou et ce point ; le rollback relâche le verrou).
        if existing_contrib and existing_contrib.status == ContributionStatus.CONFIRMED:
            raise ConflictError(f"{member.full_name} a déjà cotisé pour {month:02d}/{year}.")

        current_balance = float(balance.balance)
        new_balance = current_balance + data.amount

        # 7. Crée la transaction
        tx = Transaction(
            type=TransactionType.DEPOSIT,
            kind=TransactionKind.DEPOSIT,
            batch_id=uuid.uuid4(),
            amount=data.amount,
            balance_after=new_balance,
            member_id=uuid.UUID(data.member_id),
            performed_by=treasurer.id,
            status=TransactionStatus.CONFIRMED,
            description=data.description
            or (f"Cotisation de {member.full_name} — {data.amount:,.0f} FCFA"),
            performed_at=datetime.now(UTC),
        )
        self._db.add(tx)

        # 8. Met à jour le solde
        balance.balance = new_balance

        await self._db.flush()

        # 9. Confirme la contribution du mois en cours — en mode fixe,
        # on persiste le ``contribution_mode`` et l'``expected_amount``
        # calculés ci-dessus à partir de l'échéance.
        await self._confirm_contribution(
            member_id=data.member_id,
            transaction_id=tx.id,
            amount=data.amount,
            existing=existing_contrib,
            month=month,
            year=year,
            contribution_mode=contribution_mode,
            expected_amount=expected_amount,
        )

        notification_service = NotificationService(self._db)
        await notification_service.send_contribution_received_broadcast(
            member_name=member.full_name,
            amount=data.amount,
            triggered_by_id=str(treasurer.id),
        )

        # 7. Audit log
        self._db.add(
            AuditLog(
                member_id=treasurer.id,
                action=AuditAction.CONFIRM,
                entity_type="transaction",
                entity_id=tx.id,
                new_values={
                    "amount": data.amount,
                    "member_id": data.member_id,
                    "balance_after": new_balance,
                },
            )
        )

        return TransactionResponse.from_model(
            tx,
            member_name=member.full_name,
            performed_by_name=treasurer.full_name,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # DÉPENSE
    # ─────────────────────────────────────────────────────────────────────────

    async def record_expense(
        self,
        data: ExpenseRequest,
        treasurer: Member,
    ) -> TransactionResponse:
        # Verrou + garde : la caisse DOIT être initialisée avant tout débit.
        balance = await require_initialized_balance(self._db)
        current_balance = float(balance.balance)

        if data.amount > current_balance:
            raise BusinessRuleError(
                f"Solde insuffisant. Solde actuel : {current_balance:,.0f} FCFA, "
                f"dépense demandée : {data.amount:,.0f} FCFA."
            )

        new_balance = current_balance - data.amount

        tx = Transaction(
            type=TransactionType.EXPENSE,
            kind=TransactionKind.EXPENSE,
            batch_id=uuid.uuid4(),
            amount=data.amount,
            balance_after=new_balance,
            performed_by=treasurer.id,
            status=TransactionStatus.CONFIRMED,
            description=data.description,
            project_id=uuid.UUID(data.project_id) if data.project_id else None,
            performed_at=datetime.now(UTC),
        )
        self._db.add(tx)

        balance.balance = new_balance

        await self._db.flush()

        # Met à jour le budget_spent du projet si lié
        if data.project_id:
            project_result = await self._db.execute(
                select(Project).where(Project.id == uuid.UUID(data.project_id))
            )
            project = project_result.scalar_one_or_none()
            if project:
                project.budget_spent = float(project.budget_spent or 0) + data.amount

        notification_service = NotificationService(self._db)
        await notification_service.send_expense_broadcast(
            description=data.description,
            amount=data.amount,
            triggered_by_id=str(treasurer.id),
        )

        self._db.add(
            AuditLog(
                member_id=treasurer.id,
                action=AuditAction.CREATE,
                entity_type="transaction",
                entity_id=tx.id,
                new_values={
                    "amount": data.amount,
                    "description": data.description,
                    "balance_after": new_balance,
                    "project_id": data.project_id,
                },
            )
        )

        return TransactionResponse.from_model(
            tx,
            performed_by_name=treasurer.full_name,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # LECTURE
    # ─────────────────────────────────────────────────────────────────────────

    async def get_balance(self) -> BalanceResponse:
        """Retourne le solde actuel de la caisse."""
        balance = await self._get_or_create_balance()

        # Charge le nom du comptable qui a initialisé si disponible
        initialized_by_name = None
        if balance.initialized_by:
            result = await self._db.execute(
                select(Member).where(Member.id == balance.initialized_by)
            )
            initializer = result.scalar_one_or_none()
            if initializer:
                initialized_by_name = initializer.full_name

        return BalanceResponse(
            balance=float(balance.balance),
            initial_balance=float(balance.initial_balance),
            initialized_at=(balance.initialized_at.isoformat() if balance.initialized_at else None),
            initialized_by_name=initialized_by_name,
        )

    @staticmethod
    def _current_month_window(now: datetime) -> tuple[datetime, datetime]:
        """
        Retourne [1er du mois courant, 1er du mois suivant[ en UTC.
        Gère décembre → janvier (incrémentation de l'année).
        """
        start = datetime(now.year, now.month, 1, tzinfo=UTC)
        if now.month == 12:
            end = datetime(now.year + 1, 1, 1, tzinfo=UTC)
        else:
            end = datetime(now.year, now.month + 1, 1, tzinfo=UTC)
        return start, end

    async def get_summary(self) -> TreasurySummaryResponse:
        """
        Résumé agrégé de la caisse :
          - cotisations (dépôts confirmés) du mois courant UTC
          - total des dépenses confirmées (sans limite de date)

        La carte des cotisations du mois exclut les arriérés : un dépôt
        enregistré ce mois dont la cotisation liée porte sur un autre
        mois (``contribution_month/year`` != mois en cours) n'est pas
        comptabilisé. Le solde de la caisse, lui, inclut ces dépôts.

        Calculs effectués côté SQL (SUM/COUNT) pour ne pas charger
        les transactions en mémoire. coalesce(..., 0) pour éviter NULL.
        """
        now = datetime.now(UTC)
        start, end = self._current_month_window(now)

        # Montants : somme des lignes (les lignes d'une même action
        # restent individuelles en comptabilité).
        # Compte : nombre d'OPÉRATIONS (groupes) = nb de coalesce(batch_id,id)
        # distincts. Une cotisation familiale ou un règlement d'arriérés
        # multi-mois compte pour 1, pas pour N.
        group_key = func.coalesce(Transaction.batch_id, Transaction.id)

        deposit_stmt = (
            select(
                func.coalesce(func.sum(Transaction.amount), 0),
                func.count(func.distinct(group_key)),
            )
            .select_from(Transaction)
            .outerjoin(Contribution, Contribution.transaction_id == Transaction.id)
            .where(
                Transaction.type == TransactionType.DEPOSIT,
                Transaction.status == TransactionStatus.CONFIRMED,
                Transaction.performed_at >= start,
                Transaction.performed_at < end,
                or_(
                    Contribution.id.is_(None),
                    and_(
                        Contribution.contribution_month == now.month,
                        Contribution.contribution_year == now.year,
                    ),
                ),
            )
        )
        deposit_result = await self._db.execute(deposit_stmt)
        month_sum, month_count = deposit_result.one()

        expense_stmt = select(
            func.coalesce(func.sum(Transaction.amount), 0),
            func.count(func.distinct(group_key)),
        ).where(
            Transaction.type == TransactionType.EXPENSE,
            Transaction.status == TransactionStatus.CONFIRMED,
        )
        expense_result = await self._db.execute(expense_stmt)
        total_sum, total_count = expense_result.one()

        return TreasurySummaryResponse(
            month=now.month,
            year=now.year,
            month_contributions=float(month_sum or 0),
            month_contributions_count=int(month_count or 0),
            total_expenses=float(total_sum or 0),
            expenses_count=int(total_count or 0),
        )

    async def get_eligible(self) -> EligibleResponse:
        """
        Retourne les membres actifs et les familles qui n'ont pas encore
        de cotisation confirmée pour le mois en cours (UTC serveur).

        - ``member_ids`` : ids des membres actifs sans cotisation
          confirmée ce mois.
        - ``families`` : pour chaque famille qui a au moins un membre
          actif encore éligible, son id et le nombre de ses membres
          actifs restants (non encore confirmés).
        """
        now = datetime.now(UTC)
        month, year = now.month, now.year

        # IDs des membres qui ont déjà cotisé ce mois (status confirmed).
        confirmed_ids_subquery = (
            select(Contribution.member_id)
            .where(
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
                Contribution.status == ContributionStatus.CONFIRMED,
            )
            .scalar_subquery()
        )

        # Membres actifs non confirmés ce mois.
        eligible_result = await self._db.execute(
            select(Member.id).where(
                Member.status == MemberStatus.ACTIVE,
                Member.id.not_in(confirmed_ids_subquery),
            )
        )
        eligible_member_ids = [str(mid) for mid in eligible_result.scalars().all()]
        eligible_member_ids_set = set(eligible_member_ids)

        # Familles + leurs membres actifs.
        families_result = await self._db.execute(
            select(Family.id, FamilyMember.member_id, Member.status)
            .join(FamilyMember, FamilyMember.family_id == Family.id)
            .join(Member, Member.id == FamilyMember.member_id)
            .where(Member.status == MemberStatus.ACTIVE)
        )

        remaining_by_family: dict[str, int] = {}
        for family_id, member_id, _status in families_result.all():
            fid = str(family_id)
            if str(member_id) in eligible_member_ids_set:
                remaining_by_family[fid] = remaining_by_family.get(fid, 0) + 1

        families = [
            EligibleFamilyResponse(id=fid, remaining_count=count)
            for fid, count in remaining_by_family.items()
        ]

        return EligibleResponse(
            month=month,
            year=year,
            member_ids=eligible_member_ids,
            families=families,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # ARRIÉRÉS
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _month_index(year: int, month: int) -> int:
        """Convertit (année, mois) en index monotone année*12 + (mois-1)."""
        return year * 12 + (month - 1)

    @staticmethod
    def _member_start(member: Member) -> datetime | None:
        """Date d'inscription du membre : ``joined_at`` si présent, sinon
        ``created_at``. ``None`` si aucun des deux n'est posé (improbable
        en pratique — safety net)."""
        return member.joined_at or getattr(member, "created_at", None)

    def _first_due_month(
        self,
        member: Member,
        treasury_initialized_at: datetime,
    ) -> tuple[int, int] | None:
        """Premier mois dû pour ce membre.

        Le mois de départ est le PLUS RÉCENT entre l'inscription du
        membre et l'initialisation de la caisse : on ne demande pas
        d'arriérés pour les mois antérieurs à l'une ou l'autre.
        """
        member_start = self._member_start(member)
        if member_start is None:
            return None
        start = max(member_start, treasury_initialized_at)
        return start.year, start.month

    async def get_arrears(self) -> ArrearsListResponse:
        """Liste les membres actifs ayant des mois non cotisés.

        Les mois dus viennent désormais de ``contribution_dues`` : pour
        chaque échéance strictement antérieure au mois en cours, sans
        cotisation CONFIRMED, on renvoie (month, year, mode,
        expected_amount).
        """
        # Rattrape les trous d'échéances AVANT de les lire : on ne se
        # repose pas sur un scheduler hypothétique pour servir la bonne
        # liste.
        await ensure_dues(self._db)

        now = datetime.now(UTC)
        current_idx = self._month_index(now.year, now.month)

        # Mode + montant fixe courants.
        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        contribution_mode = asso_settings.contribution_mode if asso_settings else "free"
        fixed_amount = (
            float(asso_settings.fixed_amount)
            if asso_settings and asso_settings.fixed_amount is not None
            else None
        )

        # Sans caisse initialisée, aucun arriéré possible.
        balance_result = await self._db.execute(select(TreasuryBalance))
        balance = balance_result.scalar_one_or_none()
        if balance is None or balance.initialized_at is None:
            return ArrearsListResponse(
                contribution_mode=contribution_mode,
                fixed_amount=fixed_amount,
                members=[],
            )

        # Tous les membres actifs.
        members_result = await self._db.execute(
            select(Member).where(Member.status == MemberStatus.ACTIVE).order_by(Member.full_name)
        )
        active_members = list(members_result.scalars().all())
        if not active_members:
            return ArrearsListResponse(
                contribution_mode=contribution_mode,
                fixed_amount=fixed_amount,
                members=[],
            )
        active_ids = [m.id for m in active_members]

        # Échéances passées des membres actifs.
        dues_result = await self._db.execute(
            select(ContributionDue).where(ContributionDue.member_id.in_(active_ids))
        )
        dues_by_member: dict[uuid.UUID, list[ContributionDue]] = {}
        for due in dues_result.scalars().all():
            dues_by_member.setdefault(due.member_id, []).append(due)

        # Mois CONFIRMED pour exclure les mois déjà payés.
        confirmed_result = await self._db.execute(
            select(
                Contribution.member_id,
                Contribution.contribution_month,
                Contribution.contribution_year,
            ).where(
                Contribution.member_id.in_(active_ids),
                Contribution.status == ContributionStatus.CONFIRMED,
            )
        )
        confirmed_set: set[tuple[uuid.UUID, int, int]] = {
            (mid, m, y) for mid, m, y in confirmed_result.all()
        }

        members_response: list[ArrearsMemberResponse] = []
        for member in active_members:
            months_due: list[ArrearsMonth] = []
            for due in sorted(dues_by_member.get(member.id, []), key=lambda d: (d.year, d.month)):
                idx = self._month_index(due.year, due.month)
                if idx >= current_idx:
                    continue
                if (member.id, due.month, due.year) in confirmed_set:
                    continue
                months_due.append(
                    ArrearsMonth(
                        month=due.month,
                        year=due.year,
                        mode=due.mode,
                        expected_amount=(
                            float(due.expected_amount) if due.expected_amount is not None else None
                        ),
                    )
                )
            if months_due:
                members_response.append(
                    ArrearsMemberResponse(
                        member_id=str(member.id),
                        full_name=member.full_name,
                        months_due=months_due,
                    )
                )

        return ArrearsListResponse(
            contribution_mode=contribution_mode,
            fixed_amount=fixed_amount,
            members=members_response,
        )

    async def record_arrears(
        self,
        data: ArrearsPaymentRequest,
        treasurer: Member,
    ) -> ArrearsPaymentResponse:
        """Enregistre le paiement d'un ou plusieurs mois d'arriérés.

        La dette est désormais l'ensemble des échéances FIXE des mois
        passés sans cotisation CONFIRMED. Les mois free restent payables
        librement et ne bloquent pas la cotisation du mois en cours.

        ``include_current=true`` ajoute le règlement du mois en cours au
        même rollback SQL ; il n'est accepté que si toutes les dettes
        FIXE du membre sont incluses. Le mois en cours forme une
        opération distincte (``kind=deposit``, autre ``batch_id``).
        """
        # Rattrape les échéances avant de prendre une décision.
        await ensure_dues(self._db)

        try:
            member_uuid = uuid.UUID(data.member_id)
        except ValueError as exc:
            raise BusinessRuleError(f"member_id invalide : {data.member_id}") from exc

        member_result = await self._db.execute(select(Member).where(Member.id == member_uuid))
        member = member_result.scalar_one_or_none()
        if not member:
            raise NotFoundError("Membre", data.member_id)
        if member.status != MemberStatus.ACTIVE:
            raise BusinessRuleError(
                f"{member.full_name} n'est pas actif : règlement d'arriérés refusé."
            )

        # Doublons dans la requête : refus immédiat, aucune écriture.
        requested_keys = [(m.month, m.year) for m in data.months]
        if len(requested_keys) != len(set(requested_keys)):
            raise BusinessRuleError("La liste des mois contient des doublons.")

        # Mode courant (pour renseigner la réponse et pour validation).
        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        if not asso_settings:
            raise BusinessRuleError(
                "Les paramètres de l'association ne sont pas configurés. "
                "Contactez l'administrateur."
            )
        contribution_mode = asso_settings.contribution_mode

        # Verrou + garde : caisse initialisée. PRIS AVANT toute lecture
        # des cotisations, pour sérialiser les règlements concurrents.
        balance = await require_initialized_balance(self._db)
        assert balance.initialized_at is not None  # garanti par le garde

        now = datetime.now(UTC)
        current_idx = self._month_index(now.year, now.month)

        # Échéances existantes du membre (toutes), indexées par mois.
        dues_result = await self._db.execute(
            select(ContributionDue).where(ContributionDue.member_id == member_uuid)
        )
        dues_by_key: dict[tuple[int, int], ContributionDue] = {
            (d.month, d.year): d for d in dues_result.scalars().all()
        }

        # Cotisations déjà présentes pour le membre.
        contribs_result = await self._db.execute(
            select(Contribution).where(Contribution.member_id == member_uuid)
        )
        all_member_contribs = contribs_result.scalars().all()
        contribs_by_key: dict[tuple[int, int], Contribution] = {
            (c.contribution_month, c.contribution_year): c for c in all_member_contribs
        }

        # Validation « mois dû ».
        per_month_amounts: dict[tuple[int, int], float] = {}
        per_month_expected: dict[tuple[int, int], float | None] = {}
        per_month_mode: dict[tuple[int, int], str] = {}
        for p in data.months:
            key = (p.month, p.year)
            idx = self._month_index(p.year, p.month)
            if idx >= current_idx:
                raise BusinessRuleError(
                    f"{p.month:02d}/{p.year} n'est pas un mois d'arriéré "
                    "(pas strictement antérieur au mois en cours)."
                )
            due = dues_by_key.get(key)
            if due is None:
                raise BusinessRuleError(
                    f"{p.month:02d}/{p.year} n'est pas un mois dû pour {member.full_name}."
                )
            mode_for_month = due.mode
            per_month_mode[key] = mode_for_month
            if mode_for_month == "fixed":
                if due.expected_amount is None:
                    raise BusinessRuleError(
                        f"Aucun montant attendu pour {p.month:02d}/{p.year} : "
                        f"classez d'abord {member.full_name}."
                    )
                per_month_amounts[key] = float(due.expected_amount)
                per_month_expected[key] = float(due.expected_amount)
            else:
                if p.amount is None:
                    raise BusinessRuleError(
                        f"Montant manquant pour {p.month:02d}/{p.year} en mode libre."
                    )
                per_month_amounts[key] = float(p.amount)
                per_month_expected[key] = None

        # Validation « déjà confirmée » : refus TOTAL avant toute écriture.
        for key in requested_keys:
            existing = contribs_by_key.get(key)
            if existing and existing.status == ContributionStatus.CONFIRMED:
                raise ConflictError(f"{member.full_name} a déjà cotisé pour {key[0]:02d}/{key[1]}.")

        # Les mois FIXE demandés doivent être exactement les N plus
        # anciennes dettes FIXE (pas de saut). Les mois free restent
        # réglables librement et n'imposent aucun ordre.
        requested_fixed_keys = {k for k, m in per_month_mode.items() if m == "fixed"}
        if requested_fixed_keys:
            all_fixed_debts = await member_fixed_debts(self._db, member_id=member_uuid)
            # Déjà triées de la plus ancienne à la plus récente.
            debt_keys_ordered = [(d.month, d.year) for d in all_fixed_debts]
            n = len(requested_fixed_keys)
            expected_prefix = set(debt_keys_ordered[:n])
            if requested_fixed_keys != expected_prefix:
                # Pour l'utilisateur : lister toutes les dettes strictement
                # plus anciennes que la plus ancienne demande qui ne sont
                # pas dans la liste — c'est ce qui bloque le règlement.
                newest_requested_idx = max(self._month_index(y, m) for m, y in requested_fixed_keys)
                missing = [
                    k
                    for k in debt_keys_ordered
                    if self._month_index(k[1], k[0]) <= newest_requested_idx
                    and k not in requested_fixed_keys
                ]
                if not missing:
                    # Cas rare : les montants demandés sautent mais ne sont pas
                    # les plus anciens — on cite au moins la plus ancienne.
                    missing = debt_keys_ordered[:n]
                raise BusinessRuleError(
                    "Réglez d'abord les mois d'arriérés les plus anciens : "
                    + ", ".join(f"{m:02d}/{y}" for m, y in missing)
                )

        # Si include_current, toutes les dettes FIXE DOIVENT être présentes.
        current_due: ContributionDue | None = dues_by_key.get((now.month, now.year))
        current_contrib: Contribution | None = contribs_by_key.get((now.month, now.year))
        pay_current = False
        if data.include_current:
            all_fixed_debts = await member_fixed_debts(self._db, member_id=member_uuid)
            requested_fixed_keys = {k for k, m in per_month_mode.items() if m == "fixed"}
            missing = [
                (d.month, d.year)
                for d in all_fixed_debts
                if (d.month, d.year) not in requested_fixed_keys
            ]
            if missing:
                raise BusinessRuleError(
                    "Pour régler aussi le mois en cours, incluez d'abord "
                    "toutes les dettes : " + ", ".join(f"{m:02d}/{y}" for m, y in missing)
                )
            if current_contrib and current_contrib.status == ContributionStatus.CONFIRMED:
                raise ConflictError(
                    f"{member.full_name} a déjà cotisé pour {now.month:02d}/{now.year}."
                )
            if current_due is None:
                raise BusinessRuleError(
                    f"Aucune échéance pour le mois en cours de {member.full_name}."
                )
            if current_due.mode == "fixed":
                if current_due.expected_amount is None:
                    raise BusinessRuleError(
                        f"{member.full_name} n'a pas de catégorie : "
                        "classez-le avant d'enregistrer sa cotisation."
                    )
                current_amount = float(current_due.expected_amount)
            else:
                raise BusinessRuleError(
                    "Le mois en cours est en mode libre : utilisez le paiement libre ordinaire."
                )
            pay_current = True

        # À partir d'ici, plus de refus possible → on écrit.
        ordered_keys = sorted(requested_keys, key=lambda k: self._month_index(k[1], k[0]))
        running_balance = float(balance.balance)
        results: list[ArrearsMonthTransactionResponse] = []
        total_amount = 0.0
        arrears_batch_id = uuid.uuid4()

        for month_num, year_num in ordered_keys:
            amount = per_month_amounts[(month_num, year_num)]
            expected = per_month_expected[(month_num, year_num)]
            mode_for_month = per_month_mode[(month_num, year_num)]
            running_balance = round(running_balance + amount, 2)
            total_amount = round(total_amount + amount, 2)

            tx = Transaction(
                type=TransactionType.DEPOSIT,
                kind=TransactionKind.ARREARS,
                batch_id=arrears_batch_id,
                amount=amount,
                balance_after=running_balance,
                member_id=member_uuid,
                performed_by=treasurer.id,
                status=TransactionStatus.CONFIRMED,
                description=f"Arriéré {member.full_name} — {month_num:02d}/{year_num}",
                performed_at=now,
            )
            self._db.add(tx)
            await self._db.flush()

            existing = contribs_by_key.get((month_num, year_num))
            if existing is not None:
                existing.status = ContributionStatus.CONFIRMED
                existing.transaction_id = tx.id
                existing.amount = amount
                existing.expected_amount = expected
                existing.contribution_mode = mode_for_month
                existing.confirmed_at = now
                existing.recorded_at = now
                existing.recorded_by = treasurer.id
                contribution = existing
            else:
                contribution = Contribution(
                    member_id=member_uuid,
                    transaction_id=tx.id,
                    contribution_month=month_num,
                    contribution_year=year_num,
                    status=ContributionStatus.CONFIRMED,
                    amount=amount,
                    expected_amount=expected,
                    contribution_mode=mode_for_month,
                    declared_at=now,
                    confirmed_at=now,
                    recorded_at=now,
                    recorded_by=treasurer.id,
                )
                self._db.add(contribution)
                await self._db.flush()

            self._db.add(
                AuditLog(
                    member_id=treasurer.id,
                    action=AuditAction.CONFIRM,
                    entity_type="transaction",
                    entity_id=tx.id,
                    new_values={
                        "kind": "arrears",
                        "target_member_id": str(member_uuid),
                        "contribution_id": str(contribution.id),
                        "contribution_month": month_num,
                        "contribution_year": year_num,
                        "amount": amount,
                        "balance_after": running_balance,
                    },
                )
            )

            results.append(
                ArrearsMonthTransactionResponse(
                    month=month_num,
                    year=year_num,
                    amount=amount,
                    transaction_id=str(tx.id),
                    contribution_id=str(contribution.id),
                    balance_after=running_balance,
                )
            )

        # Mois en cours : opération distincte (kind=deposit, batch_id différent).
        if pay_current:
            current_batch_id = uuid.uuid4()
            running_balance = round(running_balance + current_amount, 2)
            total_amount = round(total_amount + current_amount, 2)

            tx_current = Transaction(
                type=TransactionType.DEPOSIT,
                kind=TransactionKind.DEPOSIT,
                batch_id=current_batch_id,
                amount=current_amount,
                balance_after=running_balance,
                member_id=member_uuid,
                performed_by=treasurer.id,
                status=TransactionStatus.CONFIRMED,
                description=(f"Cotisation {member.full_name} — {now.month:02d}/{now.year}"),
                performed_at=now,
            )
            self._db.add(tx_current)
            await self._db.flush()

            if current_contrib is not None:
                current_contrib.status = ContributionStatus.CONFIRMED
                current_contrib.transaction_id = tx_current.id
                current_contrib.amount = current_amount
                current_contrib.expected_amount = current_amount
                current_contrib.contribution_mode = "fixed"
                current_contrib.confirmed_at = now
                current_contrib.recorded_at = now
                current_contrib.recorded_by = treasurer.id
                c_cur = current_contrib
            else:
                c_cur = Contribution(
                    member_id=member_uuid,
                    transaction_id=tx_current.id,
                    contribution_month=now.month,
                    contribution_year=now.year,
                    status=ContributionStatus.CONFIRMED,
                    amount=current_amount,
                    expected_amount=current_amount,
                    contribution_mode="fixed",
                    declared_at=now,
                    confirmed_at=now,
                    recorded_at=now,
                    recorded_by=treasurer.id,
                )
                self._db.add(c_cur)
                await self._db.flush()

            self._db.add(
                AuditLog(
                    member_id=treasurer.id,
                    action=AuditAction.CONFIRM,
                    entity_type="transaction",
                    entity_id=tx_current.id,
                    new_values={
                        "kind": "deposit",
                        "target_member_id": str(member_uuid),
                        "contribution_id": str(c_cur.id),
                        "contribution_month": now.month,
                        "contribution_year": now.year,
                        "amount": current_amount,
                        "balance_after": running_balance,
                    },
                )
            )

            results.append(
                ArrearsMonthTransactionResponse(
                    month=now.month,
                    year=now.year,
                    amount=current_amount,
                    transaction_id=str(tx_current.id),
                    contribution_id=str(c_cur.id),
                    balance_after=running_balance,
                )
            )

        balance.balance = running_balance
        await self._db.flush()

        return ArrearsPaymentResponse(
            member_id=str(member_uuid),
            member_name=member.full_name,
            contribution_mode=contribution_mode,
            total_amount=total_amount,
            balance_after=running_balance,
            transactions=results,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # OPÉRATIONS GROUPÉES — GET /treasury/operations
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _encode_cursor(performed_at: datetime, group_key: uuid.UUID) -> str:
        """Encode (performed_at, group_key) en curseur opaque base64 URL-safe.

        Le client n'est pas censé le parser : c'est un jeton opaque, qu'il
        renvoie tel quel au tour suivant.
        """
        payload = json.dumps(
            {"p": performed_at.isoformat(), "g": str(group_key)},
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
        """Décode un curseur. Lève ``ValidationError`` (422) si invalide.

        Un curseur non base64, non JSON, mal formé, ou dont l'UUID/la date
        ne parsent pas, est refusé — on ne renvoie jamais un 500 pour ça.
        """
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
            performed_at = datetime.fromisoformat(data["p"])
            group_key = uuid.UUID(data["g"])
        except (binascii.Error, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
            raise ValidationError("Curseur invalide") from exc
        return performed_at, group_key

    @staticmethod
    def _kind_filter(kind: str | None) -> list:
        """Convertit le paramètre ``kind`` en clause SQL côté ``transactions``.

        - ``None``      : aucun filtre (toutes les opérations).
        - ``deposit``   : cotisations individuelles ET familiales.
        - ``arrears``   : règlements d'arriérés.
        - ``expense``   : dépenses.
        - toute autre valeur est refusée par Pydantic avant d'arriver ici.
        """
        if kind is None:
            return []
        if kind == "deposit":
            return [Transaction.kind.in_(("deposit", "family"))]
        return [Transaction.kind == kind]

    async def get_operations(
        self,
        *,
        kind: str | None = None,
        limit: int = 10,
        cursor: str | None = None,
    ) -> OperationsPage:
        """Historique groupé de la caisse : une opération par action du trésorier.

        Groupement par ``coalesce(batch_id, id)``. Tri stable
        ``(performed_at DESC, group_key DESC)``. Pagination par curseur
        opaque sur ce couple — un groupe ne peut être coupé entre deux
        pages. Nombre de requêtes constant quelle que soit la taille
        de la page (pas de N+1).
        """
        # Borne défensive : limit est déjà clampé côté router, mais on
        # ne fait pas confiance à l'appelant du service.
        limit = max(1, min(int(limit), 50))

        kind_filters = self._kind_filter(kind)

        group_key_col = func.coalesce(Transaction.batch_id, Transaction.id)

        # ── Étape 1 : total d'opérations correspondant au filtre.
        total_stmt = select(func.count(func.distinct(group_key_col))).where(*kind_filters)
        total_result = await self._db.execute(total_stmt)
        total = int(total_result.scalar_one() or 0)

        # ── Étape 2 : agrégat par groupe en UNE seule requête.
        # Chaque action du trésorier produit N lignes DU MÊME ``kind``
        # (deposit/family/arrears/expense/init) : les balances au sein
        # d'un groupe sont donc monotones et ``MAX(balance_after)``
        # donne le solde après la dernière écriture. ``MIN(description)``
        # renvoie une description représentative (toutes les lignes
        # d'un groupe en portent une variante du même motif).
        # PostgreSQL ne fournit ni ``min(uuid)`` ni ``max(uuid)`` : pour
        # chaque colonne UUID (``performed_by``, ``project_id``,
        # ``member_id``) on prend donc le premier élément de
        # ``array_agg`` — N'IMPORTE quelle ligne du groupe convient, car
        # ``performed_by`` et ``project_id`` sont identiques pour toutes
        # les lignes d'une même action, et ``member_id`` ne sert
        # qu'aux opérations individuelles (deposit, arrears). Pour une
        # cotisation familiale, ``member_name`` est forcé à ``None`` en
        # Python ; on expose ``member_count`` à la place.
        agg_subq = (
            select(
                group_key_col.label("group_key"),
                func.min(Transaction.performed_at).label("performed_at"),
                func.sum(Transaction.amount).label("total_amount"),
                func.count(Transaction.id).label("line_count"),
                func.min(Transaction.kind).label("kind"),
                func.array_agg(Transaction.performed_by)[1].label("performed_by"),
                func.array_agg(Transaction.project_id)[1].label("project_id"),
                func.min(Transaction.family_name).label("family_name"),
                func.array_agg(Transaction.member_id)[1].label("first_member_id"),
                func.max(Transaction.balance_after).label("balance_after"),
                func.min(Transaction.description).label("description"),
            )
            .where(*kind_filters)
            .group_by(group_key_col)
            .subquery()
        )

        page_stmt = select(
            agg_subq.c.group_key,
            agg_subq.c.performed_at,
            agg_subq.c.total_amount,
            agg_subq.c.line_count,
            agg_subq.c.kind,
            agg_subq.c.performed_by,
            agg_subq.c.project_id,
            agg_subq.c.family_name,
            agg_subq.c.first_member_id,
            agg_subq.c.balance_after,
            agg_subq.c.description,
        )

        # ── Étape 4 : curseur. (performed_at, group_key) < curseur en DESC.
        if cursor is not None:
            cur_perf_at, cur_key = self._decode_cursor(cursor)
            page_stmt = page_stmt.where(
                tuple_(agg_subq.c.performed_at, agg_subq.c.group_key) < tuple_(cur_perf_at, cur_key)
            )

        # On fetch ``limit + 1`` pour savoir s'il reste une page sans
        # second COUNT par groupe.
        page_stmt = page_stmt.order_by(
            agg_subq.c.performed_at.desc(),
            agg_subq.c.group_key.desc(),
        ).limit(limit + 1)

        page_result = await self._db.execute(page_stmt)
        rows = page_result.all()

        has_next = len(rows) > limit
        rows = rows[:limit]

        if not rows:
            return OperationsPage(operations=[], next_cursor=None, total=total)

        # ── Étape 5 : bulk-load des noms et titres via 3 requêtes constantes.
        performer_ids = {r.performed_by for r in rows if r.performed_by is not None}
        member_ids = {r.first_member_id for r in rows if r.first_member_id is not None}
        project_ids = {r.project_id for r in rows if r.project_id is not None}
        group_keys = [r.group_key for r in rows]

        performers_by_id: dict[uuid.UUID, str] = {}
        if performer_ids:
            res = await self._db.execute(
                select(Member.id, Member.full_name).where(Member.id.in_(performer_ids))
            )
            performers_by_id = {mid: name for mid, name in res.all()}

        members_by_id: dict[uuid.UUID, str] = {}
        if member_ids:
            res = await self._db.execute(
                select(Member.id, Member.full_name).where(Member.id.in_(member_ids))
            )
            members_by_id = {mid: name for mid, name in res.all()}

        projects_by_id: dict[uuid.UUID, str] = {}
        if project_ids:
            res = await self._db.execute(
                select(Project.id, Project.title).where(Project.id.in_(project_ids))
            )
            projects_by_id = {pid: title for pid, title in res.all()}

        # ── Étape 6 : mois d'arriérés pour les groupes de la page (1 seule requête).
        months_by_group: dict[uuid.UUID, list[tuple[int, int]]] = {}
        arrears_keys = [r.group_key for r in rows if r.kind == "arrears"]
        if arrears_keys:
            months_stmt = (
                select(
                    group_key_col.label("group_key"),
                    Contribution.contribution_month,
                    Contribution.contribution_year,
                )
                .select_from(Transaction)
                .join(Contribution, Contribution.transaction_id == Transaction.id)
                .where(
                    Transaction.kind == "arrears",
                    group_key_col.in_(arrears_keys),
                )
            )
            res = await self._db.execute(months_stmt)
            for gk, month, year in res.all():
                months_by_group.setdefault(gk, []).append((month, year))
            # Tri ascendant stable (année puis mois).
            for gk in months_by_group:
                months_by_group[gk].sort(key=lambda t: (t[1], t[0]))

        # ── Étape 7 : construction de la réponse.
        operations: list[OperationResponse] = []
        for r in rows:
            kind_str = r.kind
            is_family = kind_str == "family"
            member_name: str | None = None
            if not is_family and r.first_member_id is not None:
                member_name = members_by_id.get(r.first_member_id)
            member_count: int | None = int(r.line_count) if is_family else None
            months: list[OperationMonth] | None = None
            if kind_str == "arrears":
                months = [
                    OperationMonth(month=m, year=y) for m, y in months_by_group.get(r.group_key, [])
                ]

            operations.append(
                OperationResponse(
                    id=str(r.group_key),
                    kind=kind_str,
                    amount=float(r.total_amount or 0),
                    balance_after=float(r.balance_after or 0),
                    performed_at=r.performed_at.isoformat(),
                    performed_by_name=performers_by_id.get(r.performed_by, "") or "",
                    member_name=member_name,
                    family_name=r.family_name,
                    member_count=member_count,
                    months=months,
                    description=r.description,
                    project_title=(
                        projects_by_id.get(r.project_id) if r.project_id is not None else None
                    ),
                )
            )

        next_cursor: str | None = None
        if has_next:
            last = rows[-1]
            next_cursor = self._encode_cursor(last.performed_at, last.group_key)

        # ``group_keys`` sert à la cohérence de la page (pas d'autres usages).
        del group_keys

        return OperationsPage(operations=operations, next_cursor=next_cursor, total=total)

    # Descriptions auto-générées côté serveur pour un dépôt individuel.
    # Un ``note`` d'opération ne renvoie une description de dépôt que si
    # elle a bien été saisie par le trésorier : ces patrons permettent de
    # distinguer le texte généré automatiquement du texte client.
    _AUTO_DEPOSIT_DESCRIPTION_PATTERNS = (
        # confirm_deposit : « Cotisation de <nom> — <montant> FCFA ».
        re.compile(r"^Cotisation de .+ — [\d,]+ FCFA$"),
        # contributions/service : « Cotisation <nom> — MM/YYYY ».
        re.compile(r"^Cotisation .+ — \d{2}/\d{4}$"),
    )

    @classmethod
    def _deposit_note(cls, description: str | None) -> str | None:
        """Renvoie la description seulement si saisie par le trésorier.

        Pour un dépôt, la description peut être soit saisie par le
        trésorier (``POST /treasury/deposit`` avec ``description``), soit
        générée automatiquement (fallback de ``confirm_deposit`` ou
        toujours pour ``POST /contributions``). Seule la première doit
        remonter dans ``note``.
        """
        if description is None:
            return None
        if any(p.match(description) for p in cls._AUTO_DEPOSIT_DESCRIPTION_PATTERNS):
            return None
        return description

    async def get_operation(self, operation_id: str) -> OperationDetailResponse:
        """Détail d'une opération = toutes les lignes du groupe ``coalesce(batch_id, id)``.

        - ``operation_id`` mal formé → ``ValidationError`` (422).
        - Groupe vide → ``NotFoundError`` (404).
        - Nombre de requêtes constant : 1 (lignes + cotisation liée) +
          jusqu'à 3 bulk-lookups (trésorier, projet, membres).
        """
        try:
            op_uuid = uuid.UUID(operation_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValidationError("Identifiant d'opération invalide") from exc

        group_key = func.coalesce(Transaction.batch_id, Transaction.id)

        # 1 seule requête pour toutes les lignes + leur cotisation éventuelle.
        rows_result = await self._db.execute(
            select(
                Transaction.id.label("tx_id"),
                Transaction.kind,
                Transaction.amount,
                Transaction.balance_after,
                Transaction.performed_at,
                Transaction.performed_by,
                Transaction.member_id,
                Transaction.project_id,
                Transaction.family_name,
                Transaction.description,
                Contribution.contribution_month,
                Contribution.contribution_year,
            )
            .select_from(Transaction)
            .outerjoin(Contribution, Contribution.transaction_id == Transaction.id)
            .where(group_key == op_uuid)
        )
        rows = rows_result.all()
        if not rows:
            raise NotFoundError("Opération", operation_id)

        first = rows[0]
        kind_str = first.kind
        total_amount = float(sum(float(r.amount) for r in rows))
        # Toutes les lignes d'un groupe partagent le même ``kind`` : pour
        # un deposit/family/arrears, les ``balance_after`` sont croissants ;
        # pour expense et init, il n'y a qu'une ligne.
        balance_after = max(float(r.balance_after) for r in rows)
        performed_at = min(r.performed_at for r in rows)
        performed_by_id = first.performed_by
        project_id = first.project_id
        family_name = first.family_name
        description = next((r.description for r in rows if r.description is not None), None)

        # balance_before : dépend du type d'opération.
        if kind_str == TransactionKind.INIT.value:
            balance_before: float | None = None
        elif kind_str == TransactionKind.EXPENSE.value:
            balance_before = balance_after + total_amount
        else:  # deposit, family, arrears
            balance_before = balance_after - total_amount

        # Bulk-lookups constants.
        performed_by_name = ""
        if performed_by_id is not None:
            res = await self._db.execute(
                select(Member.full_name).where(Member.id == performed_by_id)
            )
            performed_by_name = res.scalar_one_or_none() or ""

        project_title: str | None = None
        if project_id is not None:
            res = await self._db.execute(select(Project.title).where(Project.id == project_id))
            project_title = res.scalar_one_or_none()

        member_ids_needed = {r.member_id for r in rows if r.member_id is not None}
        members_by_id: dict[uuid.UUID, str] = {}
        if member_ids_needed:
            res = await self._db.execute(
                select(Member.id, Member.full_name).where(Member.id.in_(member_ids_needed))
            )
            members_by_id = {mid: name for mid, name in res.all()}

        # Construction des lignes selon le type.
        lines: list[OperationLine] = []
        if kind_str == TransactionKind.FAMILY.value:
            lines = [
                OperationLine(
                    member_name=members_by_id.get(r.member_id) if r.member_id else None,
                    amount=float(r.amount),
                    month=r.contribution_month,
                    year=r.contribution_year,
                )
                for r in rows
            ]
            # Trié par nom ; les noms ``None`` (membre supprimé) en fin.
            lines.sort(key=lambda ln: (ln.member_name is None, ln.member_name or ""))
        elif kind_str == TransactionKind.ARREARS.value:
            lines = [
                OperationLine(
                    member_name=members_by_id.get(r.member_id) if r.member_id else None,
                    amount=float(r.amount),
                    month=r.contribution_month,
                    year=r.contribution_year,
                )
                for r in rows
            ]
            lines.sort(key=lambda ln: (ln.year or 0, ln.month or 0))
        elif kind_str == TransactionKind.DEPOSIT.value:
            r = rows[0]
            lines = [
                OperationLine(
                    member_name=members_by_id.get(r.member_id) if r.member_id else None,
                    amount=float(r.amount),
                    month=r.contribution_month,
                    year=r.contribution_year,
                )
            ]
        # expense et init : lines reste vide.

        # Champs calculés pour la compatibilité avec OperationResponse.
        is_family = kind_str == TransactionKind.FAMILY.value
        member_name: str | None = None
        if not is_family and first.member_id is not None:
            member_name = members_by_id.get(first.member_id)
        member_count = len(rows) if is_family else None

        months: list[OperationMonth] | None = None
        if kind_str == TransactionKind.ARREARS.value:
            pairs = sorted(
                {
                    (r.contribution_month, r.contribution_year)
                    for r in rows
                    if r.contribution_month is not None and r.contribution_year is not None
                },
                key=lambda t: (t[1], t[0]),
            )
            months = [OperationMonth(month=m, year=y) for m, y in pairs]

        # ``note`` : description "utile" selon le type d'opération.
        if kind_str == TransactionKind.EXPENSE.value:
            note = description
        elif kind_str == TransactionKind.DEPOSIT.value:
            note = self._deposit_note(description)
        else:  # family, arrears, init
            note = None

        reference = str(op_uuid)[:8].upper()

        return OperationDetailResponse(
            id=str(op_uuid),
            reference=reference,
            kind=kind_str,
            amount=total_amount,
            balance_after=balance_after,
            balance_before=balance_before,
            performed_at=performed_at.isoformat(),
            performed_by_name=performed_by_name,
            member_name=member_name,
            family_name=family_name,
            member_count=member_count,
            months=months,
            description=description,
            project_title=project_title,
            note=note,
            lines=lines,
        )

    async def get_transactions(
        self,
        limit: int = 50,
        offset: int = 0,
        transaction_type: str | None = None,
    ) -> tuple[list[TransactionResponse], int]:
        # Requête principale
        stmt = select(Transaction)
        count_stmt = select(func.count(Transaction.id))

        if transaction_type:
            stmt = stmt.where(Transaction.type == transaction_type)
            count_stmt = count_stmt.where(Transaction.type == transaction_type)

        # Plus récent en premier
        stmt = stmt.order_by(Transaction.performed_at.desc()).limit(limit).offset(offset)

        result = await self._db.execute(stmt)
        transactions = result.scalars().all()

        count_result = await self._db.execute(count_stmt)
        total = count_result.scalar_one()

        # Convertit en responses
        # Pour simplifier, on charge les noms séparément
        # (évite une jointure complexe pour ce volume de données)
        responses = []
        for tx in transactions:
            member_name = None
            if tx.member_id:
                m_result = await self._db.execute(
                    select(Member.full_name).where(Member.id == tx.member_id)
                )
                member_name = m_result.scalar_one_or_none()

            project_title = None
            if tx.project_id:
                p_result = await self._db.execute(
                    select(Project.title).where(Project.id == tx.project_id)
                )
                project_title = p_result.scalar_one_or_none()

            performer_result = await self._db.execute(
                select(Member.full_name).where(Member.id == tx.performed_by)
            )
            performed_by_name = performer_result.scalar_one_or_none() or ""

            responses.append(
                TransactionResponse.from_model(
                    tx,
                    member_name=member_name,
                    project_title=project_title,
                    performed_by_name=performed_by_name,
                )
            )

        return responses, total

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS PRIVÉS
    # ─────────────────────────────────────────────────────────────────────────

    async def _validate_and_activate_project(
        self,
        project: Project,
        treasurer: Member,
    ) -> None:
        current_status = ProjectStatus(project.status)

        # Statuts terminaux : impossible de dépenser
        if current_status in _TERMINAL_PROJECT_STATUSES:
            status_label = _STATUS_LABELS.get(current_status, current_status.value)
            raise BusinessRuleError(
                f"Impossible d'enregistrer une dépense pour le projet '{project.title}' : "
                f"il est en statut '{status_label}'. "
                f"Un projet terminé, abandonné ou annulé ne peut plus recevoir de dépenses."
            )

        # Passage automatique de draft ou suspended → in_progress
        if current_status in (ProjectStatus.DRAFT, ProjectStatus.SUSPENDED):
            # Vérification : un projet draft sans budget ne peut pas démarrer
            if current_status == ProjectStatus.DRAFT and project.budget_allocated is None:
                raise BusinessRuleError(
                    f"Impossible d'enregistrer une dépense pour le projet '{project.title}' : "
                    f"il est en brouillon et n'a pas de budget défini. "
                    f"Ajoutez un budget au projet avant d'enregistrer des dépenses."
                )

            old_status = project.status
            project.status = ProjectStatus.IN_PROGRESS

            # Audit log pour tracer le changement automatique de statut
            self._db.add(
                AuditLog(
                    member_id=treasurer.id,
                    action=AuditAction.UPDATE,
                    entity_type="project",
                    entity_id=project.id,
                    old_values={"status": old_status},
                    new_values={
                        "status": ProjectStatus.IN_PROGRESS,
                        "auto_transition": True,
                        "reason": "Dépense enregistrée — passage automatique en cours",
                    },
                )
            )

    async def _confirm_contribution(
        self,
        member_id: str,
        transaction_id: uuid.UUID,
        amount: float,
        existing: Contribution | None,
        month: int,
        year: int,
        contribution_mode: str,
        expected_amount: float | None,
    ) -> None:
        """Confirme la cotisation du mois ou en crée une nouvelle.

        ``contribution_mode`` et ``expected_amount`` sont imposés par le
        chemin d'appel : en mode fixe, ils viennent de l'échéance du mois
        (``ContributionDue``) et PAS du champ hérité
        ``association_settings.fixed_amount``.
        """
        now = datetime.now(UTC)

        if existing is not None:
            existing.status = ContributionStatus.CONFIRMED
            existing.transaction_id = transaction_id
            existing.amount = amount
            existing.expected_amount = expected_amount
            existing.contribution_mode = contribution_mode
            existing.confirmed_at = now
            return

        new_contribution = Contribution(
            member_id=uuid.UUID(member_id),
            transaction_id=transaction_id,
            contribution_month=month,
            contribution_year=year,
            status=ContributionStatus.CONFIRMED,
            amount=amount,
            expected_amount=expected_amount,
            contribution_mode=contribution_mode,
            confirmed_at=now,
        )
        self._db.add(new_contribution)
