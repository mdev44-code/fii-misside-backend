"""Tests de la fonctionnalité « arriérés ».

Les arriérés permettent d'enregistrer le paiement de mois passés par un
membre actif. Mêmes rôles que ``POST /treasury/deposit``.

Règles couvertes :

1. Mois dus : strictement antérieurs au mois en cours, à partir du PLUS
   RÉCENT entre l'inscription du membre et l'initialisation de la
   caisse, sans cotisation CONFIRMED.
2. ``GET /treasury/arrears`` : retourne pour chaque membre actif avec
   arriérés son id et la liste (month, year), plus ``contribution_mode``
   et ``fixed_amount``.
3. ``POST /treasury/arrears`` :
   - mode libre : montant positif par mois (sinon refus),
   - mode fixe : montant fixe courant, les amounts client sont ignorés,
   - verrou FOR UPDATE AVANT la lecture des cotisations,
   - TOUT ou RIEN : mois non dû / doublon / déjà confirmée = refus total,
   - une transaction + une contribution CONFIRMED par mois, balance_after
     cumulatif, description ``Arriéré <nom> — MM/YYYY``, audit log.
4. Résumé : un dépôt dont la cotisation liée est pour un autre mois
   n'est pas compté dans ``month_contributions`` ; le solde l'inclut.
5. Bornes : premier mois dû (plus récent entre inscription et init),
   passage d'année (déc → jan), solde = somme des mouvements.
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


def _settings(
    *, mode: str = "free", fixed_amount: float | None = None
) -> AssociationSettings:
    s = AssociationSettings(contribution_mode=mode, currency="XOF")
    s.id = uuid.uuid4()
    s.fixed_amount = fixed_amount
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


# ─────────────────────────────────────────────────────────────────────────────
# AsyncSession mock (FIFO)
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
    """Fige ``datetime.now(UTC)`` dans ``treasury.service``."""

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


async def test_get_arrears_lists_due_months(monkeypatch) -> None:
    """Un membre actif avec deux mois non cotisés est listé avec ses mois."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    # Caisse initialisée le 15 janvier 2026 ; membre inscrit avant → le
    # premier mois dû est janvier 2026.
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
        created_at=datetime(2025, 12, 1, tzinfo=UTC),
    )
    settings = _settings(mode="free")

    # Aucune cotisation confirmée pour ce membre → 01, 02, 03 2026 dus.
    db = _QueueSession(
        scalars=[settings, balance],
        scalars_all=[[member]],
        rows_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.get_arrears()

    assert response.contribution_mode == "free"
    assert response.fixed_amount is None
    assert len(response.members) == 1
    m = response.members[0]
    assert m.member_id == str(member.id)
    due = [(x.month, x.year) for x in m.months_due]
    assert due == [(1, 2026), (2, 2026), (3, 2026)]


async def test_get_arrears_start_is_most_recent_of_member_or_init(monkeypatch) -> None:
    """Membre inscrit APRÈS l'initialisation → début = inscription.

    L'initialisation est en janvier, le membre rejoint en mars :
    seul mars est dû en avril (pas janvier/février).
    """
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(
        joined_at=datetime(2026, 3, 5, tzinfo=UTC),
        created_at=datetime(2025, 10, 1, tzinfo=UTC),  # ignoré (joined_at présent)
    )

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member]],
        rows_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.get_arrears()
    assert len(response.members) == 1
    assert [(x.month, x.year) for x in response.members[0].months_due] == [(3, 2026)]


async def test_get_arrears_excludes_confirmed_months(monkeypatch) -> None:
    """Un mois déjà CONFIRMED ne figure pas dans la liste des mois dus."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
    )

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member]],
        # Février déjà confirmé → 01 et 03 restent dus.
        rows_all=[[(member.id, 2, 2026)]],
    )
    svc = TreasuryService(db)

    response = await svc.get_arrears()
    assert len(response.members) == 1
    due = [(x.month, x.year) for x in response.members[0].months_due]
    assert due == [(1, 2026), (3, 2026)]


async def test_get_arrears_empty_when_nothing_due(monkeypatch) -> None:
    """Caisse initialisée ce mois-ci + membre inscrit ce mois-ci → rien."""
    _freeze_now(monkeypatch, datetime(2026, 1, 20, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(joined_at=datetime(2026, 1, 16, tzinfo=UTC))

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member]],
        rows_all=[[]],
    )
    svc = TreasuryService(db)
    response = await svc.get_arrears()
    assert response.members == []


async def test_get_arrears_fixed_mode_returns_fixed_amount(monkeypatch) -> None:
    """En mode fixe, ``fixed_amount`` est renvoyé pour permettre l'affichage."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[_settings(mode="fixed", fixed_amount=5_000.0), balance],
        scalars_all=[[member]],
        rows_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.get_arrears()
    assert response.contribution_mode == "fixed"
    assert response.fixed_amount == 5_000.0


async def test_get_arrears_empty_when_treasury_not_initialized(monkeypatch) -> None:
    """Sans caisse initialisée, aucun arriéré possible."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))

    db = _QueueSession(scalars=[_settings(), None])
    svc = TreasuryService(db)

    response = await svc.get_arrears()
    assert response.members == []


# ─────────────────────────────────────────────────────────────────────────────
# POST /treasury/arrears — mode libre
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_free_mode_cumulative_balance_and_sum(monkeypatch) -> None:
    """Deux mois en mode libre : sum(tx.amount) = total, balance_after cumulatif."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=10_000.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],  # aucune cotisation existante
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
    # Ordre : du plus ancien au plus récent (janvier avant février).
    assert txs[0].description == f"Arriéré {member.full_name} — 01/2026"
    assert txs[1].description == f"Arriéré {member.full_name} — 02/2026"
    # Sum = total_amount.
    cents = sum(round(float(t.amount) * 100) for t in txs)
    assert cents == round(5_000.0 * 100)
    # balance_after cumulatif.
    assert float(txs[0].balance_after) == 12_000.0
    assert float(txs[1].balance_after) == 15_000.0
    # Solde final.
    assert float(balance.balance) == 15_000.0
    assert response.total_amount == 5_000.0
    assert response.balance_after == 15_000.0
    assert [(t.month, t.year) for t in response.transactions] == [(1, 2026), (2, 2026)]


async def test_record_arrears_creates_contribution_and_audit_log(monkeypatch) -> None:
    """Une Contribution CONFIRMED + un AuditLog par mois réglé."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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
    assert logs[0].new_values["contribution_month"] == 3
    assert logs[0].new_values["contribution_year"] == 2026


async def test_record_arrears_updates_existing_non_confirmed(monkeypatch) -> None:
    """Une Contribution DECLARED existante est confirmée (pas de doublon)."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    existing = _contribution(
        member_id=member.id,
        month=2,
        year=2026,
        status=ContributionStatus.DECLARED.value,
    )

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[existing]],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[ArrearsMonthPayment(month=2, year=2026, amount=1_000.0)],
        ),
        treasurer=_treasurer(),
    )

    # Pas de nouvelle Contribution : l'existante est passée à CONFIRMED.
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

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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
# POST /treasury/arrears — mode fixe
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_fixed_mode_ignores_client_amounts(monkeypatch) -> None:
    """Mode fixe : le montant client est ignoré, le ``fixed_amount`` courant s'applique."""
    _freeze_now(monkeypatch, datetime(2026, 4, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[
            member,
            _settings(mode="fixed", fixed_amount=5_000.0),
            balance,
        ],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                # Montant client farfelu : ignoré.
                ArrearsMonthPayment(month=1, year=2026, amount=99_999.0),
                ArrearsMonthPayment(month=2, year=2026, amount=1.0),
            ],
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 2
    assert all(float(t.amount) == 5_000.0 for t in txs)
    assert float(balance.balance) == 10_000.0
    # Snapshot ``expected_amount`` = montant fixe.
    contribs = [o for o in db.added if isinstance(o, Contribution)]
    assert all(float(c.expected_amount) == 5_000.0 for c in contribs)
    assert response.contribution_mode == "fixed"


# ─────────────────────────────────────────────────────────────────────────────
# POST /treasury/arrears — Tout-ou-rien
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_refuses_current_month(monkeypatch) -> None:
    """Un mois courant n'est pas un arriéré → refus, base intacte."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    before = float(balance.balance)

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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


async def test_record_arrears_refuses_future_month(monkeypatch) -> None:
    """Un mois futur est refusé sans aucune écriture."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError):
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=5, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )

    assert _writes(db) == []


async def test_record_arrears_refuses_month_before_first_due(monkeypatch) -> None:
    """Un mois antérieur au premier mois dû → refus, rien n'est écrit.

    Borne du premier mois dû : plus récent entre inscription et init.
    Ici le membre est inscrit en février, donc janvier (antérieur) n'est
    pas dû même si la caisse a été initialisée avant.
    """
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2026, 2, 10, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[ArrearsMonthPayment(month=1, year=2026, amount=1_000.0)],
            ),
            treasurer=_treasurer(),
        )

    assert "antérieur" in excinfo.value.message.lower()
    assert _writes(db) == []


async def test_record_arrears_boundary_first_due_month_accepted(monkeypatch) -> None:
    """Le mois du premier mois dû (février 2026) est accepté."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2026, 2, 10, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[ArrearsMonthPayment(month=2, year=2026, amount=1_500.0)],
        ),
        treasurer=_treasurer(),
    )

    assert response.total_amount == 1_500.0
    assert response.transactions[0].month == 2


async def test_record_arrears_refuses_duplicate_in_request(monkeypatch) -> None:
    """Un doublon dans la liste des mois → refus, aucune écriture."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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
    """Un mois déjà CONFIRMED → 409, aucune transaction créée, solde intact."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2026, 1, 15, tzinfo=UTC))
    before = float(balance.balance)

    already = _contribution(
        member_id=member.id,
        month=2,
        year=2026,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
    )

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[already]],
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
    # Aucune écriture pour janvier non plus : TOUT ou RIEN.
    assert _writes(db) == []
    assert float(balance.balance) == before


async def test_record_arrears_unknown_member(monkeypatch) -> None:
    """Membre inexistant → 404, pas d'accès à la caisse."""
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
    """Un membre non actif ne peut pas régler d'arriérés."""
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

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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
# Passage d'année : décembre → janvier
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_arrears_handles_year_rollover(monkeypatch) -> None:
    """En février 2026, décembre 2025 et janvier 2026 peuvent être dus."""
    _freeze_now(monkeypatch, datetime(2026, 2, 5, tzinfo=UTC))
    balance = _balance(initialized_at=datetime(2025, 12, 1, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 11, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[_settings(), balance],
        scalars_all=[[member]],
        rows_all=[[]],
    )
    svc = TreasuryService(db)

    response = await svc.get_arrears()
    due = [(x.month, x.year) for x in response.members[0].months_due]
    assert due == [(12, 2025), (1, 2026)]


async def test_record_arrears_accepts_year_rollover(monkeypatch) -> None:
    """Un arriéré sur décembre année n-1 passe : balance_after cumulatif."""
    _freeze_now(monkeypatch, datetime(2026, 2, 5, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 11, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2025, 12, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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

    # Ordre chronologique : déc-2025 avant jan-2026.
    assert [(t.month, t.year) for t in response.transactions] == [
        (12, 2025),
        (1, 2026),
    ]
    assert response.balance_after == 5_000.0


# ─────────────────────────────────────────────────────────────────────────────
# Cohérence : solde = initial + somme des mouvements
# ─────────────────────────────────────────────────────────────────────────────


async def test_balance_equals_initial_plus_sum_of_arrears(monkeypatch) -> None:
    """Après plusieurs arriérés, balance = initial + Σ des amounts."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=10_000.0, initialized_at=datetime(2026, 1, 15, tzinfo=UTC))

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        scalars_all=[[]],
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
    # Dernière balance_after = balance final.
    assert round(float(txs[-1].balance_after), 2) == round(float(balance.balance), 2)
    # Chaque transaction est bien un dépôt confirmé.
    for t in txs:
        assert t.type == TransactionType.DEPOSIT
        assert t.status == TransactionStatus.CONFIRMED


# ─────────────────────────────────────────────────────────────────────────────
# Résumé de trésorerie : la carte du mois exclut les arriérés
# ─────────────────────────────────────────────────────────────────────────────


async def test_summary_month_card_excludes_arrears_transactions(monkeypatch) -> None:
    """La requête du résumé inclut une condition qui exclut un dépôt
    enregistré ce mois mais lié à une cotisation d'un autre mois.

    On vérifie côté SQL : le statement de ``month_contributions`` fait
    un LEFT JOIN sur ``contributions`` et filtre par ``contribution_month``
    / ``contribution_year`` = mois en cours (ou absence de cotisation).
    """
    _freeze_now(monkeypatch, datetime(2026, 7, 15, 10, 0, tzinfo=UTC))

    calls: list = []

    async def execute(stmt):
        calls.append(stmt)
        result = MagicMock()
        if len(calls) == 1:
            result.one = MagicMock(return_value=(0, 0))
        else:
            result.one = MagicMock(return_value=(0, 0))
        return result

    db = MagicMock()
    db.execute = execute
    svc = TreasuryService(db)

    await svc.get_summary()

    deposit_sql = str(calls[0].compile()).lower()
    # Jointure et filtre par mois/année sur la cotisation présents.
    assert "left outer join contributions" in deposit_sql
    assert "contribution_month" in deposit_sql
    assert "contribution_year" in deposit_sql
    # Les bornes temporelles du mois courant restent présentes.
    bind_values = calls[0].compile().params.values()
    datetimes = sorted(v for v in bind_values if isinstance(v, datetime))
    assert datetimes == [
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 8, 1, tzinfo=UTC),
    ]
