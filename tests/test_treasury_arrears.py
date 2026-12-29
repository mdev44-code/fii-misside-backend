"""Tests de la fonctionnalité « arriérés » (post-catégories).

Les mois dus viennent désormais de la table ``contribution_dues`` :
``ensure_dues`` (court-circuité en test par la fixture autouse) génère
les échéances, et ``get_arrears`` / ``record_arrears`` les lisent au
lieu de recalculer la plage depuis zéro.

Règles testées :

1. ``GET /treasury/arrears`` : liste des mois dus par membre actif,
   exposés avec ``mode`` et ``expected_amount`` (snapshots de la due).
2. ``POST /treasury/arrears`` :
   - mode libre : montant par mois obligatoire ;
   - mode fixe : le montant client est ignoré, c'est celui de la due ;
   - verrou FOR UPDATE AVANT lecture des cotisations ;
   - tout-ou-rien : mois non dû / doublon / déjà confirmé → refus total ;
   - ordre chronologique du plus ancien au plus récent ;
   - un AuditLog par ligne.
3. Résumé : la carte des cotisations du mois exclut les arriérés
   enregistrés ce mois.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from app.domains.treasury.schemas import (
    ArrearsMonthPayment,
    ArrearsPaymentRequest,
)
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import (
    AssociationSettings,
    AuditLog,
    Contribution,
    ContributionDue,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import (
    ContributionStatus,
    MemberStatus,
    Role,
    TransactionStatus,
    TransactionType,
)
from app.shared.exceptions import BusinessRuleError, ConflictError, NotFoundError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques
# ─────────────────────────────────────────────────────────────────────────────


def _member(
    *,
    name: str = "Alice",
    phone: str = "+221770000001",
    role: str = Role.MEMBER.value,
    status: str = MemberStatus.ACTIVE.value,
    joined_at: datetime | None = None,
    created_at: datetime | None = None,
) -> Member:
    m = Member(full_name=name, phone_number=phone, role=role, status=status)
    m.id = uuid.uuid4()
    m.joined_at = joined_at
    m.created_at = created_at or datetime(2026, 1, 1, tzinfo=UTC)
    return m


def _treasurer() -> Member:
    return _member(
        name="Bob Treasurer",
        phone="+221770000099",
        role=Role.TREASURER.value,
    )


def _balance(
    *,
    amount: float = 100_000.0,
    initialized_at: datetime | None = datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
) -> TreasuryBalance:
    b = TreasuryBalance(balance=amount, initial_balance=amount)
    b.id = uuid.uuid4()
    b.initialized_at = initialized_at
    b.initialized_by = uuid.uuid4() if initialized_at else None
    return b


def _settings(*, mode: str = "free", fixed_amount: float | None = None) -> AssociationSettings:
    s = AssociationSettings(contribution_mode=mode, currency="XOF")
    s.id = uuid.uuid4()
    s.fixed_amount = fixed_amount
    s.fixed_mode_started_at = None
    s.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    s.updated_by = None
    return s


def _contribution(
    *,
    member_id: uuid.UUID,
    month: int,
    year: int,
    status: str = ContributionStatus.CONFIRMED.value,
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
    c.created_at = datetime(year, month, 5, tzinfo=UTC)
    c.updated_at = c.created_at
    return c


def _due(
    *,
    member_id: uuid.UUID,
    month: int,
    year: int,
    mode: str = "free",
    expected_amount: float | None = None,
    category_name: str | None = None,
) -> ContributionDue:
    d = ContributionDue(
        member_id=member_id,
        month=month,
        year=year,
        mode=mode,
    )
    d.id = uuid.uuid4()
    d.expected_amount = expected_amount
    d.category_id = None
    d.category_name = category_name
    return d


# ─────────────────────────────────────────────────────────────────────────────
# Session mock (FIFO)
# ─────────────────────────────────────────────────────────────────────────────


class _QueueSession:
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


def _freeze_now(monkeypatch, now: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)


def _writes(session: _QueueSession) -> list:
    return [o for o in session.added if not isinstance(o, tuple)]


# ─────────────────────────────────────────────────────────────────────────────
# GET /treasury/arrears
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_arrears_lists_due_months_from_dues(monkeypatch) -> None:
    """Un membre actif avec trois mois non cotisés est listé avec ses mois."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026, mode="free"),
        _due(member_id=member.id, month=2, year=2026, mode="free"),
        _due(member_id=member.id, month=3, year=2026, mode="free"),
    ]

    # settings, balance → actifs → dues → confirmed_rows
    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member], dues],
        rows_all=[[]],
    )
    svc = TreasuryService(db)
    response = await svc.get_arrears()

    assert response.contribution_mode == "free"
    assert response.fixed_amount is None
    assert len(response.members) == 1
    m = response.members[0]
    assert m.member_id == str(member.id)
    due_pairs = [(x.month, x.year) for x in m.months_due]
    assert due_pairs == [(1, 2026), (2, 2026), (3, 2026)]
    # Mode et expected_amount exposés.
    assert all(x.mode == "free" for x in m.months_due)
    assert all(x.expected_amount is None for x in m.months_due)


async def test_get_arrears_excludes_confirmed_months(monkeypatch) -> None:
    """Un mois déjà CONFIRMED ne figure pas dans la liste des mois dus."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026, mode="free"),
        _due(member_id=member.id, month=2, year=2026, mode="free"),
        _due(member_id=member.id, month=3, year=2026, mode="free"),
    ]

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member], dues],
        # Février déjà confirmé.
        rows_all=[[(member.id, 2, 2026)]],
    )
    svc = TreasuryService(db)
    response = await svc.get_arrears()
    pairs = [(x.month, x.year) for x in response.members[0].months_due]
    assert pairs == [(1, 2026), (3, 2026)]


async def test_get_arrears_handles_year_rollover(monkeypatch) -> None:
    """En février 2026, décembre 2025 et janvier 2026 peuvent être dus."""
    _freeze_now(monkeypatch, datetime(2026, 2, 5, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2025, 12, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 11, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=12, year=2025, mode="free"),
        _due(member_id=member.id, month=1, year=2026, mode="free"),
    ]

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member], dues],
        rows_all=[[]],
    )
    svc = TreasuryService(db)
    response = await svc.get_arrears()
    pairs = [(x.month, x.year) for x in response.members[0].months_due]
    assert pairs == [(12, 2025), (1, 2026)]


async def test_get_arrears_empty_when_treasury_not_initialized(monkeypatch) -> None:
    """Sans caisse initialisée, aucun arriéré possible."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    db = _QueueSession(scalars=[_settings(), None])
    svc = TreasuryService(db)
    response = await svc.get_arrears()
    assert response.members == []


async def test_get_arrears_exposes_mode_and_expected_in_fixed(monkeypatch) -> None:
    """Mode fixe : chaque mois dû porte son ``expected_amount``."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    dues = [
        _due(
            member_id=member.id,
            month=2,
            year=2026,
            mode="fixed",
            expected_amount=7_000.0,
            category_name="Standard",
        ),
    ]

    db = _QueueSession(
        scalars=[_settings(mode="fixed", fixed_amount=5_000.0), balance],
        scalars_all=[[member], dues],
        rows_all=[[]],
    )
    svc = TreasuryService(db)
    response = await svc.get_arrears()
    assert response.contribution_mode == "fixed"
    due = response.members[0].months_due[0]
    assert due.mode == "fixed"
    assert due.expected_amount == 7_000.0


# ─────────────────────────────────────────────────────────────────────────────
# POST /treasury/arrears — mode libre
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_free_mode_cumulative_balance_and_sum(monkeypatch) -> None:
    """Deux mois en mode libre : sum(tx.amount) = total, balance_after cumulatif."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=10_000.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026),
        _due(member_id=member.id, month=2, year=2026),
    ]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],  # dues puis contribs
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=2, year=2026, amount=3_000.0),
                ArrearsMonthPayment(month=1, year=2026, amount=2_000.0),
            ],
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 2
    assert txs[0].description == f"Arriéré {member.full_name} — 01/2026"
    assert txs[1].description == f"Arriéré {member.full_name} — 02/2026"
    assert sum(float(t.amount) for t in txs) == 5_000.0
    assert float(txs[0].balance_after) == 12_000.0
    assert float(txs[1].balance_after) == 15_000.0
    assert float(balance.balance) == 15_000.0
    assert response.total_amount == 5_000.0
    assert response.balance_after == 15_000.0


async def test_record_arrears_creates_contribution_and_audit_log(monkeypatch) -> None:
    """Une Contribution CONFIRMED + un AuditLog par mois réglé."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [_due(member_id=member.id, month=3, year=2026)]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[ArrearsMonthPayment(month=3, year=2026, amount=2_500.0)],
        ),
        treasurer=_treasurer(),
    )

    contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert len(contribs) == 1
    c = contribs[0]
    assert c.contribution_month == 3
    assert c.contribution_year == 2026
    assert c.status == ContributionStatus.CONFIRMED
    assert float(c.amount) == 2_500.0

    logs = [o for o in db.added if isinstance(o, AuditLog)]
    assert len(logs) == 1
    assert logs[0].entity_type == "transaction"
    assert logs[0].new_values["kind"] == "arrears"


async def test_record_arrears_updates_existing_non_confirmed(monkeypatch) -> None:
    """Une Contribution DECLARED existante est confirmée (pas de doublon)."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [_due(member_id=member.id, month=2, year=2026)]
    existing = _contribution(
        member_id=member.id,
        month=2,
        year=2026,
        status=ContributionStatus.DECLARED.value,
    )

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, [existing]],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
        ),
        treasurer=_treasurer(),
    )

    new_contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert new_contribs == []
    assert existing.status == ContributionStatus.CONFIRMED
    assert float(existing.amount) == 1_000.0


async def test_record_arrears_free_mode_requires_amount_per_month(monkeypatch) -> None:
    """Mode libre : un mois sans ``amount`` → refus, base intacte."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    before = float(balance.balance)
    dues = [_due(member_id=member.id, month=2, year=2026)]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=2, year=2026)],
            ),
            treasurer=_treasurer(),
        )

    assert "mode libre" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert float(balance.balance) == before


# ─────────────────────────────────────────────────────────────────────────────
# POST /treasury/arrears — mode fixe (montant de la due)
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_fixed_mode_uses_due_amount(monkeypatch) -> None:
    """Mode fixe : montant de la due ; amount client ignoré."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026, mode="fixed", expected_amount=5_000.0),
        _due(member_id=member.id, month=2, year=2026, mode="fixed", expected_amount=5_000.0),
    ]

    # Validation « N plus anciennes » : member_fixed_debts →
    # rows_all (paid_result, vide) + scalars_all (dues).
    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0), balance],
        scalars_all=[dues, [], dues],
        rows_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026, amount=99_999.0),  # ignoré
                ArrearsMonthPayment(month=2, year=2026, amount=1.0),  # ignoré
            ],
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert all(float(t.amount) == 5_000.0 for t in txs)
    assert float(balance.balance) == 10_000.0
    assert response.contribution_mode == "fixed"


async def test_record_arrears_fixed_no_due_refused(monkeypatch) -> None:
    """Pas d'échéance pour le mois demandé → refus."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[], []],  # aucune due pour ce membre
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )

    assert "pas un mois dû" in excinfo.value.message.lower()
    assert _writes(db) == []


# ─────────────────────────────────────────────────────────────────────────────
# Tout-ou-rien
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_refuses_current_month(monkeypatch) -> None:
    """Un mois courant n'est pas un arriéré → refus, base intacte."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    before = float(balance.balance)

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[], []],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError):
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=4, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )

    assert _writes(db) == []
    assert db.flush_count == 0
    assert float(balance.balance) == before


async def test_record_arrears_refuses_duplicate_in_request(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[], []],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[
                    ArrearsMonthPayment(month=2, year=2026, amount=1_000.0),
                    ArrearsMonthPayment(month=2, year=2026, amount=2_000.0),
                ],
            ),
            treasurer=_treasurer(),
        )

    assert "doublon" in excinfo.value.message.lower()
    assert _writes(db) == []


async def test_record_arrears_refuses_already_confirmed_month(monkeypatch) -> None:
    """Un mois déjà CONFIRMED → 409, aucune écriture."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    before = float(balance.balance)
    dues = [
        _due(member_id=member.id, month=1, year=2026),
        _due(member_id=member.id, month=2, year=2026),
    ]
    already = _contribution(
        member_id=member.id,
        month=2,
        year=2026,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, [already]],
    )
    svc = TreasuryService(db)

    with pytest.raises(ConflictError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[
                    ArrearsMonthPayment(month=1, year=2026, amount=1_000.0),
                    ArrearsMonthPayment(month=2, year=2026, amount=1_000.0),
                ],
            ),
            treasurer=_treasurer(),
        )

    assert excinfo.value.status_code == 409
    assert "déjà cotisé" in excinfo.value.message.lower()
    assert _writes(db) == []
    assert float(balance.balance) == before


async def test_record_arrears_unknown_member(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    db = _QueueSession(scalars=[None])
    svc = TreasuryService(db)

    with pytest.raises(NotFoundError):
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(uuid.uuid4()),
                months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )


async def test_record_arrears_inactive_member_refused(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(status=MemberStatus.INACTIVE.value)
    db = _QueueSession(scalars=[member])
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError):
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Verrou FOR UPDATE avant lecture des cotisations
# ─────────────────────────────────────────────────────────────────────────────


def _for_update_index(session: _QueueSession) -> int:
    for i, stmt in enumerate(session.executed):
        if "FOR UPDATE" in str(stmt.compile()).upper():
            return i
    raise AssertionError("Aucun SELECT ... FOR UPDATE émis")


def _first_contribution_read_index(session: _QueueSession) -> int:
    for i, stmt in enumerate(session.executed):
        if "from contributions" in str(stmt.compile()).lower():
            return i
    raise AssertionError("Aucun SELECT sur contributions n'a été émis")


async def test_record_arrears_locks_before_reading_contributions(monkeypatch) -> None:
    """``record_arrears`` : FOR UPDATE précède la lecture ``contributions``."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [_due(member_id=member.id, month=2, year=2026)]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
        ),
        treasurer=_treasurer(),
    )

    lock_idx = _for_update_index(db)
    contrib_idx = _first_contribution_read_index(db)
    assert lock_idx < contrib_idx


# ─────────────────────────────────────────────────────────────────────────────
# Passage d'année
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_accepts_year_rollover(monkeypatch) -> None:
    """Un arriéré sur décembre année n-1 passe : balance_after cumulatif."""
    _freeze_now(monkeypatch, datetime(2026, 2, 5, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 11, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2025, 12, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=12, year=2025),
        _due(member_id=member.id, month=1, year=2026),
    ]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026, amount=2_000.0),
                ArrearsMonthPayment(month=12, year=2025, amount=3_000.0),
            ],
        ),
        treasurer=_treasurer(),
    )

    assert [(t.month, t.year) for t in response.transactions] == [
        (12, 2025),
        (1, 2026),
    ]
    assert response.balance_after == 5_000.0


# ─────────────────────────────────────────────────────────────────────────────
# Solde = initial + somme des mouvements
# ─────────────────────────────────────────────────────────────────────────────


async def test_balance_equals_initial_plus_sum_of_arrears(monkeypatch) -> None:
    """Après plusieurs arriérés, balance = initial + Σ des amounts."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=10_000.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026),
        _due(member_id=member.id, month=2, year=2026),
        _due(member_id=member.id, month=3, year=2026),
    ]

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[dues, []],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026, amount=1_500.0),
                ArrearsMonthPayment(month=2, year=2026, amount=2_500.0),
                ArrearsMonthPayment(month=3, year=2026, amount=1_000.0),
            ],
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    sum_amount = sum(float(t.amount) for t in txs)
    assert round(float(balance.balance), 2) == round(10_000.0 + sum_amount, 2)
    assert round(float(txs[-1].balance_after), 2) == round(float(balance.balance), 2)
    for t in txs:
        assert t.type == TransactionType.DEPOSIT
        assert t.status == TransactionStatus.CONFIRMED


# ─────────────────────────────────────────────────────────────────────────────
# Résumé : la carte du mois exclut les arriérés
# ─────────────────────────────────────────────────────────────────────────────


async def test_summary_month_card_excludes_arrears_transactions(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 7, 15, 10, 0, tzinfo=UTC))

    calls: list = []

    async def execute(stmt):
        calls.append(stmt)
        result = MagicMock()
        result.one = MagicMock(return_value=(0, 0))
        return result

    db = MagicMock()
    db.execute = execute
    svc = TreasuryService(db)

    await svc.get_summary()

    deposit_sql = str(calls[0].compile()).lower()
    assert "left outer join contributions" in deposit_sql
    assert "contribution_month" in deposit_sql
    assert "contribution_year" in deposit_sql
    bind_values = calls[0].compile().params.values()
    datetimes = sorted(v for v in bind_values if isinstance(v, datetime))
    assert datetimes == [
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 8, 1, tzinfo=UTC),
    ]
