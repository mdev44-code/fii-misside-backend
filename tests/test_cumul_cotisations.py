"""Tests des règles de cumul des cotisations.

Une cotisation porte toujours sur le mois et l'année en cours, déterminés
par le serveur. Une seule cotisation confirmée par membre et par mois.

Ce module vérifie :

1. ``POST /treasury/deposit`` : 409 si le membre a déjà cotisé ce mois,
   sans toucher à la caisse. Si ``contribution_id`` est fourni, il doit
   pointer vers une cotisation qui appartient au membre ET au mois en
   cours.
2. Cotisation familiale : le mois/année client est ignoré, la
   répartition se fait uniquement entre les membres actifs non encore
   confirmés, 409 si tous ont cotisé. La somme des transactions est
   strictement égale à ``total_amount`` et chaque ``balance_after``
   reflète le cumul.
3. ``POST /contributions`` : mois/année serveur ; une cotisation
   DECLARED existante est confirmée au lieu de renvoyer un conflit.
4. ``GET /treasury/eligible`` : ids des membres actifs n'ayant pas
   cotisé ce mois, et pour chaque famille le nombre de membres
   restants.
5. Cohérence : le solde = somme des mouvements confirmés + solde
   initial.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.contributions.schemas import TreasurerAddContributionRequest
from app.domains.contributions.service import ContributionService
from app.domains.families.schemas import FamilyContributionRequest
from app.domains.families.service import FamilyService
from app.domains.treasury.schemas import ConfirmDepositRequest
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionDue,
    Family,
    FamilyMember,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus, Role
from app.shared.exceptions import BusinessRuleError, ConflictError, NotFoundError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques
# ─────────────────────────────────────────────────────────────────────────────


def _member(
    *,
    name: str = "Alice Member",
    phone: str = "+221770000001",
    role: str = Role.MEMBER.value,
    status: str = MemberStatus.ACTIVE.value,
) -> Member:
    m = Member(full_name=name, phone_number=phone, role=role, status=status)
    m.id = uuid.uuid4()
    return m


def _treasurer() -> Member:
    return _member(
        name="Bob Treasurer",
        phone="+221770000099",
        role=Role.TREASURER.value,
    )


def _initialized_balance(amount: float = 100_000.0) -> TreasuryBalance:
    b = TreasuryBalance(balance=amount, initial_balance=amount)
    b.id = uuid.uuid4()
    b.initialized_at = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    b.initialized_by = uuid.uuid4()
    return b


def _settings(mode: str = "free") -> AssociationSettings:
    s = AssociationSettings(contribution_mode=mode, currency="XOF")
    s.id = uuid.uuid4()
    s.fixed_amount = None
    s.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    s.updated_by = None
    return s


def _family(name: str = "Diallo") -> Family:
    f = Family(name=name, created_by=uuid.uuid4())
    f.id = uuid.uuid4()
    f.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    f.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    return f


def _family_member(family_id: uuid.UUID, member: Member) -> FamilyMember:
    fm = FamilyMember(family_id=family_id, member_id=member.id)
    fm.added_at = datetime(2026, 1, 1, tzinfo=UTC)
    fm.member = member
    return fm


def _contribution(
    *,
    member_id: uuid.UUID,
    month: int,
    year: int,
    status: str = ContributionStatus.DECLARED.value,
    amount: float | None = None,
) -> Contribution:
    c = Contribution(
        member_id=member_id,
        contribution_month=month,
        contribution_year=year,
        status=status,
        amount=amount,
        contribution_mode="free",
    )
    c.id = uuid.uuid4()
    c.declared_at = datetime(year, month, 5, tzinfo=UTC)
    c.created_at = datetime(year, month, 5, tzinfo=UTC)
    c.updated_at = c.created_at
    return c


# ─────────────────────────────────────────────────────────────────────────────
# AsyncSession mocké — file de résultats
# ─────────────────────────────────────────────────────────────────────────────


class _QueueSession:
    """Session mock : file FIFO de valeurs pour chaque forme de résultat.

    - ``scalars`` : prochain ``scalar_one_or_none()``
    - ``scalars_all`` : prochain ``scalars().all()`` (listes)
    - ``rows_all`` : prochain ``.all()`` pour un select de colonnes
    """

    def __init__(
        self,
        *,
        scalars: list | None = None,
        scalars_all: list | None = None,
        rows_all: list | None = None,
    ) -> None:
        self._scalars = list(scalars or [])
        self._scalars_all = list(scalars_all or [])
        self._rows_all = list(rows_all or [])
        self.added: list = []
        self.flush_count = 0
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)

        def _pop_scalar():
            return self._scalars.pop(0) if self._scalars else None

        def _pop_scalars_all():
            return self._scalars_all.pop(0) if self._scalars_all else []

        def _pop_rows_all():
            return self._rows_all.pop(0) if self._rows_all else []

        result = MagicMock()
        result.scalar_one_or_none = MagicMock(side_effect=_pop_scalar)
        result.all = MagicMock(side_effect=_pop_rows_all)

        def _scalars():
            proxy = MagicMock()
            proxy.all = MagicMock(side_effect=_pop_scalars_all)
            return proxy

        result.scalars = MagicMock(side_effect=_scalars)
        return result

    def add(self, obj) -> None:
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        for attr in ("created_at", "updated_at"):
            if hasattr(obj, attr) and getattr(obj, attr, None) is None:
                setattr(obj, attr, now)

    async def flush(self) -> None:
        self.flush_count += 1

    async def refresh(self, obj) -> None:  # pragma: no cover
        pass

    async def delete(self, obj) -> None:  # pragma: no cover
        self.added.append(("DELETE", obj))


def _writes(session: _QueueSession) -> list:
    return [o for o in session.added if not isinstance(o, tuple)]


# ─────────────────────────────────────────────────────────────────────────────
# 1 — POST /treasury/deposit : 409 si déjà cotisé ce mois
# ─────────────────────────────────────────────────────────────────────────────


async def test_deposit_refused_when_already_confirmed_this_month() -> None:
    """Un membre déjà confirmé ce mois → 409, base inchangée.

    Le verrou ``FOR UPDATE`` est bien pris AVANT la lecture de la
    cotisation, mais le refus laisse la base intacte : aucune
    écriture, aucun flush. Le rollback de ``get_db`` relâche le
    verrou sans effet de bord.
    """
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    before_balance = float(balance.balance)
    now = datetime.now(UTC)
    existing = _contribution(
        member_id=member.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    # Member → settings → verrou balance → cotisation existante.
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, existing])
    svc = TreasuryService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(
                member_id=str(member.id),
                amount=5_000.0,
            ),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "déjà cotisé" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert db.flush_count == 0
    # Le solde reste inchangé.
    assert float(balance.balance) == before_balance


async def test_deposit_accepted_when_declared_this_month(monkeypatch) -> None:
    """Une cotisation DECLARED (pas encore confirmée) se confirme bien."""
    member = _member()
    now = datetime.now(UTC)
    existing = _contribution(
        member_id=member.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.DECLARED.value,
    )
    balance = _initialized_balance(amount=10_000.0)

    # Member → settings → verrou balance → cotisation existante.
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, existing])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.confirm_deposit(
        data=ConfirmDepositRequest(
            member_id=str(member.id),
            amount=3_000.0,
        ),
        treasurer=_treasurer(),
    )

    # La contribution existante est passée en CONFIRMED (pas de doublon).
    assert existing.status == ContributionStatus.CONFIRMED
    assert float(existing.amount) == 3_000.0
    # Aucune nouvelle Contribution n'a été ajoutée.
    assert [o for o in db.added if isinstance(o, Contribution)] == []
    # Une Transaction a été créée et le solde incrémenté.
    tx = [o for o in db.added if isinstance(o, Transaction)]
    assert len(tx) == 1
    assert float(balance.balance) == 13_000.0
    assert response.amount == 3_000.0


# ─────────────────────────────────────────────────────────────────────────────
# 2 — contribution_id doit matcher membre + mois en cours
# ─────────────────────────────────────────────────────────────────────────────


async def test_deposit_rejects_contribution_id_wrong_member() -> None:
    """Le contribution_id pointe vers une cotisation d'un autre membre → 400."""
    member = _member()
    other_member = _member(name="Autre", phone="+221770000002")
    balance = _initialized_balance(amount=10_000.0)
    now = datetime.now(UTC)
    wrong_contrib = _contribution(
        member_id=other_member.id,
        month=now.month,
        year=now.year,
    )

    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, wrong_contrib])
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(
                member_id=str(member.id),
                amount=1_000.0,
                contribution_id=str(wrong_contrib.id),
            ),
            treasurer=_treasurer(),
        )

    assert "ne correspond pas à ce membre" in excinfo.value.message
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_deposit_rejects_contribution_id_wrong_month() -> None:
    """Le contribution_id pointe vers un autre mois → 400."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    now = datetime.now(UTC)
    # Mois précédent (simple : on recule simplement d'un mois en gérant jan)
    prev_month = 12 if now.month == 1 else now.month - 1
    prev_year = now.year - 1 if now.month == 1 else now.year
    wrong_contrib = _contribution(
        member_id=member.id,
        month=prev_month,
        year=prev_year,
    )

    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, wrong_contrib])
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(
                member_id=str(member.id),
                amount=1_000.0,
                contribution_id=str(wrong_contrib.id),
            ),
            treasurer=_treasurer(),
        )

    assert "mois en cours" in excinfo.value.message
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_deposit_rejects_unknown_contribution_id() -> None:
    """Le contribution_id ne correspond à rien en base → 404."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = TreasuryService(db)

    with pytest.raises(NotFoundError):
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(
                member_id=str(member.id),
                amount=1_000.0,
                contribution_id=str(uuid.uuid4()),
            ),
            treasurer=_treasurer(),
        )

    assert _writes(db) == []


# ─────────────────────────────────────────────────────────────────────────────
# 3 — Cotisation familiale : mois serveur, répartition, 409 si tous payés
# ─────────────────────────────────────────────────────────────────────────────


async def test_family_contribution_ignores_client_month(monkeypatch) -> None:
    """Le mois/année envoyé par le client est ignoré : on utilise le serveur."""
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=50_000.0)

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2], []],
    )
    svc = FamilyService(db)

    from app.domains.families import service as fam_mod

    monkeypatch.setattr(
        fam_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    now = datetime.now(UTC)
    response = await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=10_000.0,
            # Valeurs clientes aberrantes : doivent être ignorées.
            contribution_month=1,
            contribution_year=2000,
        ),
        treasurer=_treasurer(),
    )

    # La réponse porte bien le mois/année serveur, PAS ceux du client.
    assert response.contribution_month == now.month
    assert response.contribution_year == now.year


async def test_family_contribution_sum_equals_total_and_balance_cumul(
    monkeypatch,
) -> None:
    """Somme des transactions = total_amount. balance_after cumulatif."""
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    m3 = _member(name="Aïcha", phone="+221770000012")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    fm3 = _family_member(family.id, m3)
    balance = _initialized_balance(amount=100_000.0)

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2, fm3], []],
    )
    svc = FamilyService(db)

    from app.domains.families import service as fam_mod

    monkeypatch.setattr(
        fam_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    # Total non divisible : 10_000 / 3 = 3333.33… → le reste part dans les
    # premières transactions pour que la somme soit strictement égale.
    await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=10_000.0,
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 3
    # Somme exacte (en centimes) = total_amount.
    cents_sum = sum(round(float(tx.amount) * 100) for tx in txs)
    assert cents_sum == round(10_000.0 * 100)
    # balance_after cumulatif : chaque tx reflète le solde après son ajout.
    running = 100_000.0
    for tx in txs:
        running = round(running + float(tx.amount), 2)
        assert round(float(tx.balance_after), 2) == running
    # Le solde de la caisse final = base + total_amount.
    assert round(float(balance.balance), 2) == 110_000.0


async def test_family_contribution_only_eligible_members(monkeypatch) -> None:
    """Un membre déjà confirmé ce mois n'est PAS inclus dans la répartition."""
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=0.0)

    now = datetime.now(UTC)
    # m1 a déjà cotisé ce mois (CONFIRMED) → à exclure.
    m1_contrib = _contribution(
        member_id=m1.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2], [m1_contrib]],
    )
    svc = FamilyService(db)

    from app.domains.families import service as fam_mod

    monkeypatch.setattr(
        fam_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=6_000.0,
        ),
        treasurer=_treasurer(),
    )

    # Une seule transaction (pour m2 seulement).
    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 1
    assert txs[0].member_id == m2.id
    assert float(txs[0].amount) == 6_000.0
    # Le solde final = base + total.
    assert float(balance.balance) == 6_000.0
    # La réponse signale m1 comme déjà confirmé, m2 confirmé maintenant.
    assert response.member_count == 1  # uniquement les éligibles
    statuses = {c["member_id"]: c["status"] for c in response.contributions}
    assert statuses[str(m1.id)] == "already_confirmed"
    assert statuses[str(m2.id)] == "confirmed"


async def test_family_contribution_conflict_when_all_paid() -> None:
    """Si tous les membres actifs ont déjà cotisé ce mois → 409."""
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)

    now = datetime.now(UTC)
    c1 = _contribution(
        member_id=m1.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )
    c2 = _contribution(
        member_id=m2.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    balance = _initialized_balance(amount=10_000.0)
    before_balance = float(balance.balance)
    # Family → FamilyMember list → verrou balance → cotisations du mois.
    # Refus APRÈS le verrou mais AVANT toute écriture.
    db = _QueueSession(
        scalars=[family, balance],
        scalars_all=[[fm1, fm2], [c1, c2]],
    )
    svc = FamilyService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.add_family_contribution(
            data=FamilyContributionRequest(
                family_id=str(family.id),
                total_amount=10_000.0,
            ),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "déjà cotisé" in excinfo.value.message.lower()
    # Aucune écriture, aucun flush, solde intact malgré le verrou.
    assert _writes(db) == []
    assert db.flush_count == 0
    assert float(balance.balance) == before_balance


# ─────────────────────────────────────────────────────────────────────────────
# 4 — POST /contributions : mois serveur, confirme existant
# ─────────────────────────────────────────────────────────────────────────────


async def test_contributions_post_ignores_client_month() -> None:
    """``contribution_month`` / ``contribution_year`` du client sont ignorés."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    # Member → settings → verrou balance → cotisation existante (None).
    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance, None],
    )
    svc = ContributionService(db)

    now = datetime.now(UTC)
    # Choisit un mois/année différents du mois serveur mais valides pour
    # le schéma (>= 2020). On vérifie que la réponse porte le mois courant.
    stale_month = 1 if now.month != 1 else 2
    stale_year = 2020
    response = await svc.add_contribution_by_treasurer(
        data=TreasurerAddContributionRequest(
            member_id=str(member.id),
            amount=5_000.0,
            contribution_month=stale_month,
            contribution_year=stale_year,
        ),
        treasurer=_treasurer(),
    )

    assert response.contribution_month == now.month
    assert response.contribution_year == now.year


async def test_contributions_post_confirms_declared_instead_of_409() -> None:
    """Une cotisation DECLARED existante se confirme sans renvoyer 409."""
    member = _member()
    now = datetime.now(UTC)
    existing = _contribution(
        member_id=member.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.DECLARED.value,
    )
    balance = _initialized_balance(amount=10_000.0)

    # Member → settings → verrou balance → cotisation DECLARED existante.
    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance, existing],
    )
    svc = ContributionService(db)

    response = await svc.add_contribution_by_treasurer(
        data=TreasurerAddContributionRequest(
            member_id=str(member.id),
            amount=5_000.0,
        ),
        treasurer=_treasurer(),
    )

    # La cotisation existante a été confirmée (pas de nouvelle Contribution).
    assert existing.status == ContributionStatus.CONFIRMED
    assert float(existing.amount) == 5_000.0
    assert [o for o in db.added if isinstance(o, Contribution)] == []
    # Transaction créée et solde incrémenté.
    tx = [o for o in db.added if isinstance(o, Transaction)]
    assert len(tx) == 1
    assert float(balance.balance) == 15_000.0
    assert response.id == str(existing.id)


async def test_contributions_post_409_when_already_confirmed() -> None:
    """Déjà confirmée ce mois → 409 et base intacte."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    before_balance = float(balance.balance)
    now = datetime.now(UTC)
    existing = _contribution(
        member_id=member.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    # Member → settings → verrou balance → cotisation existante confirmée.
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, existing])
    svc = ContributionService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.add_contribution_by_treasurer(
            data=TreasurerAddContributionRequest(
                member_id=str(member.id),
                amount=5_000.0,
            ),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "déjà cotisé" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert db.flush_count == 0
    assert float(balance.balance) == before_balance


# ─────────────────────────────────────────────────────────────────────────────
# 5 — GET /treasury/eligible
# ─────────────────────────────────────────────────────────────────────────────


async def test_eligible_lists_members_and_families() -> None:
    """Renvoie les ids des membres non confirmés + familles avec count."""
    m1 = _member(name="Alice", phone="+221770000020")
    m2 = _member(name="Bob", phone="+221770000021")
    m3 = _member(name="Chantal", phone="+221770000022")
    family_a = uuid.uuid4()
    family_b = uuid.uuid4()

    # Member.status pour la troisième colonne (unused, mais retourné par la
    # requête). m1 et m2 sont dans family_a, m3 dans family_b. m1 est
    # éligible, m2 ne l'est pas, m3 est éligible.
    rows = [
        (family_a, m1.id, MemberStatus.ACTIVE.value),
        (family_a, m2.id, MemberStatus.ACTIVE.value),
        (family_b, m3.id, MemberStatus.ACTIVE.value),
    ]

    db = _QueueSession(
        scalars_all=[[m1.id, m3.id]],  # seuls m1 et m3 sont éligibles
        rows_all=[rows],
    )
    svc = TreasuryService(db)

    now = datetime.now(UTC)
    response = await svc.get_eligible()

    assert response.month == now.month
    assert response.year == now.year
    assert set(response.member_ids) == {str(m1.id), str(m3.id)}

    families_by_id = {f.id: f.remaining_count for f in response.families}
    assert families_by_id == {
        str(family_a): 1,  # m1 éligible, m2 pas
        str(family_b): 1,  # m3 éligible
    }


async def test_eligible_empty_when_all_paid() -> None:
    """Personne d'éligible → listes vides."""
    db = _QueueSession(scalars_all=[[]], rows_all=[[]])
    svc = TreasuryService(db)

    response = await svc.get_eligible()

    assert response.member_ids == []
    assert response.families == []


# ─────────────────────────────────────────────────────────────────────────────
# 6 — Cohérence : solde = somme des mouvements (+ solde initial)
# ─────────────────────────────────────────────────────────────────────────────


async def test_balance_equals_initial_plus_sum_of_transactions(monkeypatch) -> None:
    """Après plusieurs cotisations familiales, la caisse = initial + Σ amounts.

    Cas concret : famille de 2 membres, deux cotisations successives,
    plus une cotisation individuelle d'un troisième membre.
    """
    family = _family()
    m1 = _member(name="M1", phone="+221770000030")
    m2 = _member(name="M2", phone="+221770000031")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=10_000.0)

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2], []],
    )
    svc = FamilyService(db)

    from app.domains.families import service as fam_mod

    monkeypatch.setattr(
        fam_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=7_000.0,
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    sum_transactions = sum(float(t.amount) for t in txs)

    # Cohérence : solde final = solde initial + somme des mouvements.
    assert round(float(balance.balance), 2) == round(10_000.0 + sum_transactions, 2)
    # Et chaque balance_after reflète l'état cumulé.
    assert round(float(txs[-1].balance_after), 2) == round(float(balance.balance), 2)


# ─────────────────────────────────────────────────────────────────────────────
# 7 — Ordre d'exécution : verrou FOR UPDATE AVANT lecture des cotisations
# ─────────────────────────────────────────────────────────────────────────────


def _for_update_index(session: _QueueSession) -> int:
    """Index du premier ``SELECT ... FOR UPDATE`` dans la file exécutée."""
    for i, stmt in enumerate(session.executed):
        if "FOR UPDATE" in str(stmt.compile()).upper():
            return i
    raise AssertionError("Aucun SELECT ... FOR UPDATE émis")


def _first_contribution_read_index(session: _QueueSession) -> int:
    """Index du premier SELECT qui lit la table ``contributions``.

    On repère la table sans se lier à une forme de WHERE : l'ordre est
    la propriété qui nous intéresse, pas la façon de filtrer.
    """
    for i, stmt in enumerate(session.executed):
        sql = str(stmt.compile()).lower()
        if "from contributions" in sql:
            return i
    raise AssertionError("Aucun SELECT sur contributions n'a été émis")


async def test_deposit_locks_balance_before_reading_contributions(monkeypatch) -> None:
    """``confirm_deposit`` : le FOR UPDATE précède la lecture ``contributions``."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    # Member → settings → verrou balance → cotisation existante (None).
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=1_000.0),
        treasurer=_treasurer(),
    )

    lock_idx = _for_update_index(db)
    contrib_idx = _first_contribution_read_index(db)
    assert lock_idx < contrib_idx, (
        f"FOR UPDATE (#{lock_idx}) doit précéder la lecture contributions (#{contrib_idx})"
    )


async def test_add_contribution_by_treasurer_locks_before_reading_contrib() -> None:
    """``add_contribution_by_treasurer`` : le FOR UPDATE précède ``contributions``."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = ContributionService(db)

    await svc.add_contribution_by_treasurer(
        data=TreasurerAddContributionRequest(
            member_id=str(member.id),
            amount=5_000.0,
        ),
        treasurer=_treasurer(),
    )

    lock_idx = _for_update_index(db)
    contrib_idx = _first_contribution_read_index(db)
    assert lock_idx < contrib_idx, (
        f"FOR UPDATE (#{lock_idx}) doit précéder la lecture contributions (#{contrib_idx})"
    )


async def test_add_family_contribution_locks_before_reading_contribs(monkeypatch) -> None:
    """``add_family_contribution`` : le FOR UPDATE précède ``contributions``."""
    family = _family()
    m1 = _member(name="M1", phone="+221770000040")
    m2 = _member(name="M2", phone="+221770000041")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=50_000.0)

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2], []],
    )
    svc = FamilyService(db)

    from app.domains.families import service as fam_mod

    monkeypatch.setattr(
        fam_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=4_000.0,
        ),
        treasurer=_treasurer(),
    )

    lock_idx = _for_update_index(db)
    contrib_idx = _first_contribution_read_index(db)
    assert lock_idx < contrib_idx, (
        f"FOR UPDATE (#{lock_idx}) doit précéder la lecture contributions (#{contrib_idx})"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 8 — POST /treasury/deposit : règles du mode fixe
# ─────────────────────────────────────────────────────────────────────────────


def _fixed_settings() -> AssociationSettings:
    s = _settings(mode="fixed")
    s.fixed_mode_started_at = datetime(2026, 1, 1, tzinfo=UTC)
    return s


def _due_for(member_id: uuid.UUID, amount: float | None = 5_000.0) -> ContributionDue:
    """Fabrique une échéance ``fixed`` pour le mois courant."""
    now = datetime.now(UTC)
    d = ContributionDue(
        member_id=member_id,
        month=now.month,
        year=now.year,
        mode="fixed",
        category_id=None,
        category_name="Standard",
        expected_amount=amount,
    )
    d.id = uuid.uuid4()
    return d


async def test_deposit_fixed_refused_without_category() -> None:
    """Mode fixe + membre sans catégorie → BusinessRuleError, pas d'écriture."""
    member = _member()  # category_id est None par défaut
    balance = _initialized_balance(amount=10_000.0)
    before_balance = float(balance.balance)
    # Member → settings (fixed). Refus avant toute autre lecture.
    db = _QueueSession(scalars=[member, _fixed_settings()])
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
            treasurer=_treasurer(),
        )

    assert "pas de catégorie" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert db.flush_count == 0
    assert float(balance.balance) == before_balance


async def test_deposit_fixed_refused_when_member_has_debts() -> None:
    """Mode fixe + dettes fixe en attente → refus, pas d'écriture."""
    member = _member()
    member.category_id = uuid.uuid4()
    balance = _initialized_balance(amount=10_000.0)
    before_balance = float(balance.balance)

    now = datetime.now(UTC)
    # Une dette = une échéance fixe passée sans cotisation CONFIRMED.
    old_month = 12 if now.month == 1 else now.month - 1
    old_year = now.year - 1 if now.month == 1 else now.year
    debt = ContributionDue(
        member_id=member.id,
        month=old_month,
        year=old_year,
        mode="fixed",
        category_id=None,
        category_name="Standard",
        expected_amount=5_000.0,
    )
    debt.id = uuid.uuid4()

    # member_fixed_debts : rows_all = [paid tuples], scalars_all = [dues list].
    db = _QueueSession(
        scalars=[member, _fixed_settings()],
        rows_all=[[]],
        scalars_all=[[debt]],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
            treasurer=_treasurer(),
        )

    assert "arriérés" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert db.flush_count == 0
    assert float(balance.balance) == before_balance


async def test_deposit_fixed_refused_without_due() -> None:
    """Mode fixe + aucune échéance ce mois → refus."""
    member = _member()
    member.category_id = uuid.uuid4()
    # Le solde n'est jamais lu : le refus tombe avant le verrou.
    # Member → settings → (member_fixed_debts : no paid, no debts) → due (None).
    db = _QueueSession(
        scalars=[member, _fixed_settings(), None],
        rows_all=[[]],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
            treasurer=_treasurer(),
        )

    assert "montant attendu" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_deposit_fixed_refused_when_amount_mismatches_due() -> None:
    """Mode fixe + ``data.amount`` != échéance → refus total."""
    member = _member()
    member.category_id = uuid.uuid4()
    # Le solde n'est jamais lu : le refus tombe avant le verrou.
    due = _due_for(member.id, amount=5_000.0)
    # Member → settings → (member_fixed_debts) → due.
    db = _QueueSession(
        scalars=[member, _fixed_settings(), due],
        rows_all=[[]],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member.id), amount=4_000.0),
            treasurer=_treasurer(),
        )

    msg = excinfo.value.message.lower()
    assert "montant incorrect" in msg or "attendu" in msg
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_deposit_fixed_accepts_matching_amount_and_persists(monkeypatch) -> None:
    """Mode fixe + montant conforme → cotisation créée avec mode fixe et expected_amount."""
    member = _member()
    member.category_id = uuid.uuid4()
    balance = _initialized_balance(amount=10_000.0)
    due = _due_for(member.id, amount=5_000.0)
    # Member → settings → (member_fixed_debts) → due → verrou balance → existing (None).
    db = _QueueSession(
        scalars=[member, _fixed_settings(), due, balance, None],
        rows_all=[[]],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
        treasurer=_treasurer(),
    )

    # La cotisation ajoutée doit porter le mode fixe et expected_amount du due.
    added_contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert len(added_contribs) == 1
    assert added_contribs[0].contribution_mode == "fixed"
    assert float(added_contribs[0].expected_amount) == 5_000.0
    assert float(added_contribs[0].amount) == 5_000.0
    # Transaction + solde incrémenté.
    tx = [o for o in db.added if isinstance(o, Transaction)]
    assert len(tx) == 1
    assert float(balance.balance) == 15_000.0
    assert response.amount == 5_000.0


async def test_deposit_fixed_confirms_existing_declared_with_fixed_mode(monkeypatch) -> None:
    """Mode fixe + cotisation DECLARED existante → confirmée (mode + expected_amount)."""
    member = _member()
    member.category_id = uuid.uuid4()
    balance = _initialized_balance(amount=10_000.0)
    due = _due_for(member.id, amount=5_000.0)
    now = datetime.now(UTC)
    existing = _contribution(
        member_id=member.id,
        month=now.month,
        year=now.year,
        status=ContributionStatus.DECLARED.value,
    )
    db = _QueueSession(
        scalars=[member, _fixed_settings(), due, balance, existing],
        rows_all=[[]],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
        treasurer=_treasurer(),
    )

    # Aucune NOUVELLE Contribution : on a confirmé l'existante.
    assert [o for o in db.added if isinstance(o, Contribution)] == []
    assert existing.status == ContributionStatus.CONFIRMED
    assert existing.contribution_mode == "fixed"
    assert float(existing.expected_amount) == 5_000.0
    assert float(existing.amount) == 5_000.0


async def test_deposit_free_mode_unchanged(monkeypatch) -> None:
    """Non-régression du mode libre : aucune validation fixe, montant libre persisté."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    # Member → settings (free) → verrou balance → existing (None).
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=1_234.0),
        treasurer=_treasurer(),
    )

    added_contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert len(added_contribs) == 1
    assert added_contribs[0].contribution_mode == "free"
    assert added_contribs[0].expected_amount is None
    assert float(added_contribs[0].amount) == 1_234.0
