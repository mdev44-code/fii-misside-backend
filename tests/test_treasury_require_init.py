"""Tests de la garde ``require_initialized_balance``.

Aucun mouvement d'argent n'est possible tant que la caisse n'a pas
été initialisée (``treasury_balance.initialized_at`` null).

Quatre chemins protégés par la même garde unique — chacun testé avec
deux scénarios : refusé avant l'initialisation (HTTP 409 + zéro écriture)
et accepté après :

  1. ``TreasuryService.confirm_deposit``
  2. ``TreasuryService.record_expense``
  3. ``ContributionService.add_contribution_by_treasurer``
  4. ``FamilyService.add_family_contribution``

La garde elle-même est également testée unitairement : verrou
``SELECT ... FOR UPDATE``, refus si table vide, refus si
``initialized_at`` est null, succès sinon.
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
from app.domains.treasury.schemas import ConfirmDepositRequest, ExpenseRequest
from app.domains.treasury.service import TreasuryService, require_initialized_balance
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    Family,
    FamilyMember,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import MemberStatus, Role
from app.shared.exceptions import ConflictError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques d'objets ORM minimalistes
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
    return _member(name="Bob Treasurer", phone="+221770000099", role=Role.TREASURER.value)


def _uninitialized_balance() -> TreasuryBalance:
    """Ligne existante mais ``initialized_at`` null → caisse non initialisée."""
    b = TreasuryBalance(balance=0, initial_balance=0)
    b.id = uuid.uuid4()
    b.initialized_at = None
    b.initialized_by = None
    return b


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


def _family_member(family_id, member) -> FamilyMember:
    fm = FamilyMember(family_id=family_id, member_id=member.id)
    fm.id = uuid.uuid4()
    fm.added_at = datetime(2026, 1, 1, tzinfo=UTC)
    fm.member = member
    return fm


# ─────────────────────────────────────────────────────────────────────────────
# Session mockée avec file de résultats
# ─────────────────────────────────────────────────────────────────────────────


class _QueueSession:
    """AsyncSession mocké — file de résultats pour ``execute()``.

    - ``scalar_queue`` : chaque appel pop la prochaine valeur, servie par
      ``result.scalar_one_or_none()``.
    - ``scalars_queue`` : chaque appel pop la prochaine liste, servie par
      ``result.scalars().all()``.
    - ``add`` empile dans ``self.added`` (attribue un UUID aux objets ORM
      sans id).
    - ``flush`` incrémente ``self.flush_count``.
    """

    def __init__(
        self,
        *,
        scalars: list | None = None,
        scalars_all: list | None = None,
    ) -> None:
        self._scalars = list(scalars or [])
        self._scalars_all = list(scalars_all or [])
        self.added: list = []
        self.flush_count = 0
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)

        # Les files ne se consomment qu'à l'appel effectif de la méthode,
        # pour qu'une requête qui lit ``scalars().all()`` ne prenne pas la
        # valeur suivante de ``scalar_one_or_none`` (et inversement).
        def _pop_scalar():
            return self._scalars.pop(0) if self._scalars else None

        def _pop_all():
            return self._scalars_all.pop(0) if self._scalars_all else []

        result = MagicMock()
        result.scalar_one_or_none = MagicMock(side_effect=_pop_scalar)

        def _scalars():
            proxy = MagicMock()
            proxy.all = MagicMock(side_effect=_pop_all)
            return proxy

        result.scalars = MagicMock(side_effect=_scalars)
        return result

    def add(self, obj) -> None:
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        # Attribue les timestamps serveur que SQLAlchemy poserait au flush
        # (server_default=func.now()) ; nécessaire aux ``.from_model(...)``
        # qui appellent ``.isoformat()`` sur ``created_at``/``updated_at``.
        now = datetime.now(UTC)
        for attr in ("created_at", "updated_at"):
            if hasattr(obj, attr) and getattr(obj, attr, None) is None:
                setattr(obj, attr, now)

    async def flush(self) -> None:
        self.flush_count += 1

    async def refresh(self, obj) -> None:  # pragma: no cover - no-op
        pass

    async def delete(self, obj) -> None:  # pragma: no cover - no-op
        self.added.append(("DELETE", obj))


def _has_for_update(stmt) -> bool:
    return "FOR UPDATE" in str(stmt.compile()).upper()


def _writes(session: _QueueSession) -> list:
    """Objets persistants ajoutés (Transaction, Contribution, AuditLog, …)."""
    return [o for o in session.added if not isinstance(o, tuple)]


# ─────────────────────────────────────────────────────────────────────────────
# 1 — Garde elle-même : verrou + refus + succès
# ─────────────────────────────────────────────────────────────────────────────


async def test_guard_refuses_when_table_is_empty() -> None:
    """Table vide → ``ConflictError`` HTTP 409 avec message explicite."""
    db = _QueueSession(scalars=[None])

    with pytest.raises(ConflictError) as excinfo:
        await require_initialized_balance(db)

    assert excinfo.value.status_code == 409
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    # Aucune mutation ne doit avoir eu lieu.
    assert db.added == []
    assert db.flush_count == 0
    # La seule requête émise doit avoir utilisé un verrou de ligne.
    assert len(db.executed) == 1
    assert _has_for_update(db.executed[0])


async def test_guard_refuses_when_initialized_at_is_null() -> None:
    """Ligne présente mais ``initialized_at`` null → même refus."""
    existing = _uninitialized_balance()
    db = _QueueSession(scalars=[existing])

    with pytest.raises(ConflictError) as excinfo:
        await require_initialized_balance(db)

    assert excinfo.value.status_code == 409
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    assert db.added == []
    assert db.flush_count == 0


async def test_guard_returns_row_when_initialized() -> None:
    """Caisse initialisée → la ligne verrouillée est retournée telle quelle."""
    existing = _initialized_balance(amount=42_000.0)
    db = _QueueSession(scalars=[existing])

    returned = await require_initialized_balance(db)

    assert returned is existing
    assert float(returned.balance) == 42_000.0
    assert _has_for_update(db.executed[0])


# ─────────────────────────────────────────────────────────────────────────────
# 2 — TreasuryService.confirm_deposit
# ─────────────────────────────────────────────────────────────────────────────


async def test_confirm_deposit_refused_before_init() -> None:
    """Dépôt refusé → ConflictError 409 et aucune écriture dans la session.

    Nouvel ordre : Member → verrou (FOR UPDATE) balance → cotisation.
    Ici la balance est absente, la garde refuse avant toute lecture
    de cotisation.
    """
    member = _member()
    db = _QueueSession(scalars=[member, None])
    svc = TreasuryService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    # Rien n'a été ajouté (ni Transaction, ni AuditLog, ni Contribution) et
    # aucun flush n'a été émis.
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_confirm_deposit_accepted_after_init(monkeypatch) -> None:
    """Caisse initialisée : passe la garde et crée la Transaction."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)

    # Scalars : Member → TreasuryBalance (verrou pris AVANT la lecture
    # des cotisations) → Contribution existante (None) → AssociationSettings
    # (dans _confirm_contribution).
    db = _QueueSession(scalars=[member, balance, None, _settings()])
    svc = TreasuryService(db)

    # Le broadcast lit d'autres tables ; on le neutralise pour cibler la garde.
    from app.domains.treasury import service as treasury_service_mod

    monkeypatch.setattr(
        treasury_service_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
        treasurer=_treasurer(),
    )

    # Une Transaction a bien été enregistrée (preuve que la garde est passée).
    tx = [o for o in db.added if isinstance(o, Transaction)]
    assert len(tx) == 1
    assert float(tx[0].amount) == 5_000.0
    # Le nouveau solde a été inscrit sur la ligne verrouillée.
    assert float(balance.balance) == 15_000.0
    assert response.amount == 5_000.0


# ─────────────────────────────────────────────────────────────────────────────
# 3 — TreasuryService.record_expense
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_expense_refused_before_init() -> None:
    db = _QueueSession(scalars=[None])  # Pas de ligne de solde
    svc = TreasuryService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.record_expense(
            data=ExpenseRequest(amount=1_000.0, description="Loyer du local"),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    assert _writes(db) == []
    assert db.flush_count == 0
    # Le verrou FOR UPDATE a été demandé.
    assert _has_for_update(db.executed[0])


async def test_record_expense_accepted_after_init(monkeypatch) -> None:
    balance = _initialized_balance(amount=20_000.0)
    db = _QueueSession(scalars=[balance])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_service_mod

    monkeypatch.setattr(
        treasury_service_mod.NotificationService,
        "send_expense_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.record_expense(
        data=ExpenseRequest(amount=3_000.0, description="Fournitures du bureau"),
        treasurer=_treasurer(),
    )

    tx = [o for o in db.added if isinstance(o, Transaction)]
    assert len(tx) == 1
    assert float(tx[0].amount) == 3_000.0
    assert float(balance.balance) == 17_000.0
    assert response.amount == 3_000.0


# ─────────────────────────────────────────────────────────────────────────────
# 4 — ContributionService.add_contribution_by_treasurer
# ─────────────────────────────────────────────────────────────────────────────


async def test_add_contribution_by_treasurer_refused_before_init() -> None:
    """La création d'une cotisation par le comptable est refusée avant init.

    Nouvel ordre : Member → AssociationSettings → verrou balance → cotisation.
    """
    member = _member()
    db = _QueueSession(scalars=[member, _settings(mode="free"), None])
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
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_add_contribution_by_treasurer_accepted_after_init() -> None:
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    # Member → settings → balance (verrou) → contribution existante (None).
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = ContributionService(db)

    response = await svc.add_contribution_by_treasurer(
        data=TreasurerAddContributionRequest(
            member_id=str(member.id),
            amount=5_000.0,
        ),
        treasurer=_treasurer(),
    )

    # Une transaction ET une contribution ont bien été créées.
    tx = [o for o in db.added if isinstance(o, Transaction)]
    contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert len(tx) == 1
    assert len(contribs) == 1
    # Le solde verrouillé a été incrémenté.
    assert float(balance.balance) == 15_000.0
    assert response.member_name == member.full_name


# ─────────────────────────────────────────────────────────────────────────────
# 5 — FamilyService.add_family_contribution
# ─────────────────────────────────────────────────────────────────────────────


async def test_add_family_contribution_refused_before_init() -> None:
    """La cotisation familiale est refusée tant que la caisse est vide.

    Nouvel ordre : Family → FamilyMember list → verrou balance → …
    Ici la balance est absente, la garde refuse avant toute lecture
    des cotisations du mois.
    """
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)

    db = _QueueSession(
        scalars=[family, None],
        scalars_all=[[fm1, fm2]],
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
    assert "Initialisez d'abord la caisse." in excinfo.value.message
    # Aucun objet persisté — ni Transaction, ni Contribution.
    assert _writes(db) == []
    assert db.flush_count == 0


async def test_add_family_contribution_accepted_after_init(monkeypatch) -> None:
    family = _family()
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=100_000.0)

    # scalars : Family → TreasuryBalance (verrou pris AVANT la lecture
    # des cotisations) → AssociationSettings.
    # scalars_all : la liste des FamilyMember, puis la liste vide des
    # cotisations du mois pour ces membres.
    db = _QueueSession(
        scalars=[family, balance, _settings(mode="free")],
        scalars_all=[[fm1, fm2], []],
    )
    svc = FamilyService(db)

    from app.domains.families import service as families_service_mod

    monkeypatch.setattr(
        families_service_mod.NotificationService,
        "send_family_contribution_broadcast",
        AsyncMock(return_value=None),
    )

    response = await svc.add_family_contribution(
        data=FamilyContributionRequest(
            family_id=str(family.id),
            total_amount=10_000.0,
        ),
        treasurer=_treasurer(),
    )

    # Deux transactions et deux contributions créées — une par membre actif.
    tx = [o for o in db.added if isinstance(o, Transaction)]
    contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert len(tx) == 2
    assert len(contribs) == 2
    # Le solde verrouillé reflète le total (un seul ajout au solde).
    assert float(balance.balance) == 110_000.0
    assert response.member_count == 2
    assert response.amount_per_member == 5_000.0
