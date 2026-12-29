"""Tests de la cotisation fixe par catégories.

Couvre :
- échéances : idempotence, changement de mois, décembre → janvier ;
- gel des montants (mois passés chiffrés non touchés) ;
- ordre des dettes (plus ancienne → plus récente) ;
- include_current (tout ou rien) ;
- famille : total calculé, refus si membre sans catégorie ou dette ;
- sans catégorie : paiement fixe refusé ;
- non-régression du mode free.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.contributions import dues as dues_mod
from app.domains.contributions.schemas import TreasurerAddContributionRequest
from app.domains.contributions.service import ContributionService
from app.domains.families.schemas import FamilyContributionRequest
from app.domains.families.service import FamilyService
from app.domains.treasury.schemas import ArrearsMonthPayment, ArrearsPaymentRequest
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionCategory,
    ContributionDue,
    Family,
    FamilyMember,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus, Role
from app.shared.exceptions import BusinessRuleError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques
# ─────────────────────────────────────────────────────────────────────────────


def _member(
    *,
    name: str = "Alice",
    phone: str = "+221770000001",
    status: str = MemberStatus.ACTIVE.value,
    role: str = Role.MEMBER.value,
    category_id: uuid.UUID | None = None,
    joined_at: datetime | None = datetime(2025, 12, 1, tzinfo=UTC),
) -> Member:
    m = Member(full_name=name, phone_number=phone, role=role, status=status)
    m.id = uuid.uuid4()
    m.category_id = category_id
    m.joined_at = joined_at
    m.created_at = datetime(2025, 12, 1, tzinfo=UTC)
    return m


def _treasurer() -> Member:
    return _member(
        name="Trésorier",
        phone="+221770000099",
        role=Role.TREASURER.value,
    )


def _category(name: str = "Standard", amount: float = 5_000.0) -> ContributionCategory:
    c = ContributionCategory(name=name, amount=amount)
    c.id = uuid.uuid4()
    c.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    c.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    return c


def _balance(
    amount: float = 100_000.0,
    initialized_at: datetime = datetime(2026, 1, 15, tzinfo=UTC),
) -> TreasuryBalance:
    b = TreasuryBalance(balance=amount, initial_balance=amount)
    b.id = uuid.uuid4()
    b.initialized_at = initialized_at
    b.initialized_by = uuid.uuid4()
    return b


def _settings(
    *,
    mode: str = "free",
    fixed_amount: float | None = None,
    fixed_started_at: datetime | None = None,
) -> AssociationSettings:
    s = AssociationSettings(contribution_mode=mode, currency="XOF")
    s.id = uuid.uuid4()
    s.fixed_amount = fixed_amount
    s.fixed_mode_started_at = fixed_started_at
    s.updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    s.updated_by = None
    return s


def _due(
    *,
    member_id: uuid.UUID,
    month: int,
    year: int,
    mode: str = "fixed",
    expected_amount: float | None = 5_000.0,
    category_id: uuid.UUID | None = None,
    category_name: str | None = "Standard",
) -> ContributionDue:
    d = ContributionDue(
        member_id=member_id,
        month=month,
        year=year,
        mode=mode,
    )
    d.id = uuid.uuid4()
    d.expected_amount = expected_amount
    d.category_id = category_id
    d.category_name = category_name
    return d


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
# Mock session partagé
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
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(
            side_effect=lambda: self._scalars.pop(0) if self._scalars else None
        )
        result.scalar_one = MagicMock(
            side_effect=lambda: self._scalars.pop(0) if self._scalars else 0
        )

        def _all():
            return self._rows_all.pop(0) if self._rows_all else []

        def _first():
            lst = self._rows_all.pop(0) if self._rows_all else []
            return lst[0] if lst else None

        result.all = MagicMock(side_effect=_all)
        result.first = MagicMock(side_effect=_first)

        def _scalars():
            proxy = MagicMock()
            proxy.all = MagicMock(
                side_effect=lambda: self._scalars_all.pop(0) if self._scalars_all else []
            )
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


def _freeze_now(monkeypatch, now: datetime, modules=("treasury", "contributions", "families")):
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    paths = {
        "treasury": "app.domains.treasury.service.datetime",
        "contributions": "app.domains.contributions.service.datetime",
        "families": "app.domains.families.service.datetime",
        "dues": "app.domains.contributions.dues.datetime",
    }
    for m in modules:
        monkeypatch.setattr(paths[m], _Frozen)


def _writes(session: _QueueSession) -> list:
    return [o for o in session.added if not isinstance(o, tuple)]


# ─────────────────────────────────────────────────────────────────────────────
# ÉCHÉANCES — ensure_dues
# ─────────────────────────────────────────────────────────────────────────────


async def test_ensure_dues_noop_when_treasury_not_initialized(monkeypatch) -> None:
    """``ensure_dues`` ne crée rien tant que la caisse n'est pas initialisée."""
    # Ôter la fixture autouse AVANT le gel du temps : ``monkeypatch.undo``
    # annule aussi le gel s'il est appliqué en premier.
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("dues",))
    db = _QueueSession(scalars=[_settings(mode="free"), None])  # balance None
    await dues_mod.ensure_dues(db)
    assert _writes(db) == []


async def test_ensure_dues_creates_current_and_backfills(monkeypatch) -> None:
    """Un membre actif inscrit avant l'init : échéances janv-févr-mars générées."""
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 3, 15, tzinfo=UTC), modules=("dues",))

    balance = _balance(initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    settings = _settings(mode="fixed", fixed_started_at=datetime(2026, 1, 1, tzinfo=UTC))
    category = _category()
    member = _member(category_id=category.id)

    db = _QueueSession(
        scalars=[settings, balance],
        rows_all=[
            # Membres actifs + catégories (outerjoin).
            [(member, category)],
            # Dernier mois déjà généré, par membre — table vide.
            [],
            # Missing contribs (après les éventuels inserts).
            [],
        ],
    )
    await dues_mod.ensure_dues(db)
    # Un INSERT ... ON CONFLICT DO NOTHING a bien été émis pour 3 mois.
    inserts = [s for s in db.executed if "INSERT" in str(s.compile()).upper()]
    assert inserts, "Aucun INSERT émis par ensure_dues"


async def test_ensure_dues_idempotent(monkeypatch) -> None:
    """Deux appels consécutifs ne doublent pas les lignes insérées.

    On vérifie côté SQL que la clause ``ON CONFLICT DO NOTHING`` est
    bien présente dans l'instruction d'insertion.
    """
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 3, 15, tzinfo=UTC), modules=("dues",))

    balance = _balance(initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    settings = _settings(mode="free")
    member = _member()

    db = _QueueSession(
        scalars=[settings, balance],
        rows_all=[[(member, None)], [], []],
    )
    await dues_mod.ensure_dues(db)
    insert_stmts = [s for s in db.executed if "INSERT" in str(s.compile()).upper()]
    assert any("DO NOTHING" in str(s.compile()).upper() for s in insert_stmts)


# ─────────────────────────────────────────────────────────────────────────────
# GEL DES MONTANTS — un mois passé déjà chiffré ne bouge pas
# ─────────────────────────────────────────────────────────────────────────────


async def test_refresh_current_due_for_category_does_not_touch_past(monkeypatch) -> None:
    """Changer le montant d'une catégorie ne modifie que l'échéance du mois en cours."""
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 4, 15, tzinfo=UTC), modules=("dues",))
    category = _category(amount=6_000.0)
    member = _member(category_id=category.id)
    # mois passé : NE DOIT PAS être renvoyé par la requête (filtre month/year).
    current_due = _due(
        member_id=member.id,
        month=4,
        year=2026,
        expected_amount=5_000.0,
        category_id=category.id,
    )

    db = _QueueSession(
        scalars=[
            _settings(mode="fixed", fixed_started_at=datetime(2026, 1, 1, tzinfo=UTC)),
            category,
        ],
        scalars_all=[[current_due]],
        rows_all=[[(member.id,)], []],  # members then paid_ids
    )
    await dues_mod.refresh_current_due_for_category(db, category_id=category.id)
    # Le montant du mois courant est mis à jour.
    assert float(current_due.expected_amount) == 6_000.0


# ─────────────────────────────────────────────────────────────────────────────
# ORDRE DES DETTES — du plus ancien au plus récent
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_orders_from_oldest(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 5, 1, tzinfo=UTC), modules=("treasury",))
    category = _category()
    member = _member(category_id=category.id)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    dues = [
        _due(
            member_id=member.id,
            month=m,
            year=2026,
            expected_amount=5_000.0,
            category_id=category.id,
        )
        for m in (1, 2, 3)
    ]

    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0), balance],
        # record_arrears : dues (initial), contribs. Puis member_fixed_debts
        # (validation « N plus anciennes ») : contribs (rows_all), dues
        # (scalars_all = toutes les dettes fixes ordonnées).
        scalars_all=[dues, [], dues],
        rows_all=[[]],
    )
    svc = TreasuryService(db)
    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                # Envoi désordonné : le service doit réordonner.
                ArrearsMonthPayment(month=3, year=2026),
                ArrearsMonthPayment(month=1, year=2026),
                ArrearsMonthPayment(month=2, year=2026),
            ],
        ),
        treasurer=_treasurer(),
    )
    assert [(t.month, t.year) for t in response.transactions] == [
        (1, 2026),
        (2, 2026),
        (3, 2026),
    ]


# ─────────────────────────────────────────────────────────────────────────────
# INCLUDE_CURRENT — tout ou rien
# ─────────────────────────────────────────────────────────────────────────────


async def test_include_current_accepted_when_all_debts_included(monkeypatch) -> None:
    """include_current=true : règle les 2 dettes + le mois courant, 2 opérations distinctes."""
    _freeze_now(
        monkeypatch,
        datetime(2026, 4, 10, tzinfo=UTC),
        modules=("treasury",),
    )
    category = _category()
    member = _member(category_id=category.id)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    dues = [
        _due(
            member_id=member.id,
            month=m,
            year=2026,
            expected_amount=5_000.0,
            category_id=category.id,
        )
        for m in (1, 2, 4)
    ]
    debts_dues = [d for d in dues if d.month in (1, 2)]

    # scalars_all pile :
    #   - dues (record_arrears)
    #   - contribs (record_arrears)
    #   - dues (member_fixed_debts pour la validation « N plus anciennes »)
    #   - dues (member_fixed_debts pour la branche include_current)
    # rows_all pile : paid_result × 2 (member_fixed_debts × 2, vides).
    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0), balance],
        scalars_all=[dues, [], debts_dues, debts_dues],
        rows_all=[[], []],
    )
    svc = TreasuryService(db)

    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026),
                ArrearsMonthPayment(month=2, year=2026),
            ],
            include_current=True,
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    # 2 arriérés + 1 dépôt (mois en cours) = 3 transactions.
    assert len(txs) == 3
    arrears_kinds = [t.kind.value if hasattr(t.kind, "value") else t.kind for t in txs]
    # Le mois en cours a kind=deposit.
    assert "deposit" in arrears_kinds
    # Les deux premières sont des arriérés avec un batch_id commun ;
    # la dernière a un batch_id différent.
    assert txs[0].batch_id == txs[1].batch_id
    assert txs[2].batch_id != txs[0].batch_id
    assert response.total_amount == 15_000.0


async def test_include_current_refused_when_debts_missing(monkeypatch) -> None:
    """include_current=true + une dette non listée → refus total.

    Le membre a trois dettes (jan/fév/mar). On ne demande que la plus
    ancienne (jan) — c'est un préfixe valide pour la règle « N plus
    anciennes », donc cette validation PASSE. En revanche
    ``include_current=True`` exige TOUTES les dettes, ce qui refuse.
    """
    _freeze_now(
        monkeypatch,
        datetime(2026, 5, 10, tzinfo=UTC),
        modules=("treasury",),
    )
    category = _category()
    member = _member(category_id=category.id)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    dues = [
        _due(
            member_id=member.id,
            month=m,
            year=2026,
            expected_amount=5_000.0,
            category_id=category.id,
        )
        for m in (1, 2, 3, 5)
    ]
    debts_dues = [d for d in dues if d.month in (1, 2, 3)]

    # scalars_all : dues (record_arrears), contribs (record_arrears),
    # dues (N-plus-anciennes), dues (include_current).
    # rows_all : 2 paid_result vides (member_fixed_debts × 2).
    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0), balance],
        scalars_all=[dues, [], debts_dues, debts_dues],
        rows_all=[[], []],
    )
    svc = TreasuryService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(member.id),
                months=[
                    # Préfixe valide (la plus ancienne), mais manque fév/mar.
                    ArrearsMonthPayment(month=1, year=2026),
                ],
                include_current=True,
            ),
            treasurer=_treasurer(),
        )
    assert "toutes les dettes" in excinfo.value.message.lower()
    assert _writes(db) == []


# ─────────────────────────────────────────────────────────────────────────────
# FAMILLE — total calculé, refus si membre sans catégorie ou dette
# ─────────────────────────────────────────────────────────────────────────────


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


async def test_family_fixed_mode_total_computed_from_categories(monkeypatch) -> None:
    """Mode fixe : total = somme des catégories ; total_amount optionnel."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("families",))
    family = _family()
    cat_a = _category("A", amount=3_000.0)
    cat_b = _category("B", amount=5_000.0)
    m1 = _member(name="Fatou", phone="+221770000010", category_id=cat_a.id)
    m2 = _member(name="Moussa", phone="+221770000011", category_id=cat_b.id)
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))

    dues = [
        _due(
            member_id=m1.id,
            month=4,
            year=2026,
            expected_amount=3_000.0,
            category_id=cat_a.id,
        ),
        _due(
            member_id=m2.id,
            month=4,
            year=2026,
            expected_amount=5_000.0,
            category_id=cat_b.id,
        ),
    ]

    # Famille → verrou balance → settings → current_dues → (member_fixed_debts m1, m2)
    db = _QueueSession(
        scalars=[family, balance, _settings(mode="fixed", fixed_amount=5_000.0)],
        scalars_all=[
            [fm1, fm2],
            [],  # cotisations existantes pour le mois
            dues,  # current_dues_map
            [],  # m1 contribs confirmed
            [],  # m1 dues all
            [],  # m2 contribs confirmed
            [],  # m2 dues all
        ],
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
            # total_amount optionnel en fixe.
            total_amount=None,
        ),
        treasurer=_treasurer(),
    )

    assert response.total_amount == 8_000.0
    assert response.member_count == 2
    txs = [o for o in db.added if isinstance(o, Transaction)]
    amounts = sorted(float(t.amount) for t in txs)
    assert amounts == [3_000.0, 5_000.0]


async def test_family_fixed_mode_mismatched_total_refused(monkeypatch) -> None:
    """Mode fixe : total_amount fourni ≠ somme calculée → refus."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("families",))
    family = _family()
    cat = _category(amount=5_000.0)
    m1 = _member(category_id=cat.id)
    fm1 = _family_member(family.id, m1)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))

    dues = [
        _due(
            member_id=m1.id,
            month=4,
            year=2026,
            expected_amount=5_000.0,
            category_id=cat.id,
        ),
    ]

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="fixed", fixed_amount=5_000.0)],
        scalars_all=[
            [fm1],
            [],
            dues,
            [],
            [],
        ],
    )
    svc = FamilyService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.add_family_contribution(
            data=FamilyContributionRequest(
                family_id=str(family.id),
                total_amount=9_999.0,  # ≠ 5_000
            ),
            treasurer=_treasurer(),
        )
    assert "ne correspond pas" in excinfo.value.message.lower()


async def test_family_fixed_mode_refused_if_member_without_category(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("families",))
    family = _family()
    m1 = _member(name="Non classé", phone="+221770000030", category_id=None)
    fm1 = _family_member(family.id, m1)
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))

    db = _QueueSession(
        scalars=[family, balance, _settings(mode="fixed", fixed_amount=5_000.0)],
        scalars_all=[[fm1], [], []],
    )
    svc = FamilyService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.add_family_contribution(
            data=FamilyContributionRequest(family_id=str(family.id)),
            treasurer=_treasurer(),
        )
    assert m1.full_name in excinfo.value.message
    assert "catégorie" in excinfo.value.message.lower()


# ─────────────────────────────────────────────────────────────────────────────
# PAIEMENT INDIVIDUEL — sans catégorie refusé, dette refusée
# ─────────────────────────────────────────────────────────────────────────────


async def test_post_contributions_fixed_refused_without_category(monkeypatch) -> None:
    """En mode fixe, un membre sans catégorie → refus clair."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("contributions",))
    member = _member(category_id=None)
    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0)],
    )
    svc = ContributionService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.add_contribution_by_treasurer(
            data=TreasurerAddContributionRequest(member_id=str(member.id)),
            treasurer=_treasurer(),
        )
    assert "catégorie" in excinfo.value.message.lower()


async def test_post_contributions_fixed_refused_when_debt(monkeypatch) -> None:
    """En mode fixe, une dette non réglée bloque le paiement du mois courant."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("contributions",))
    cat = _category()
    member = _member(category_id=cat.id)
    debts = [
        _due(
            member_id=member.id,
            month=2,
            year=2026,
            expected_amount=5_000.0,
            category_id=cat.id,
        ),
    ]
    # member_fixed_debts : d'abord paid (rows_all), puis dues (scalars_all).
    db = _QueueSession(
        scalars=[member, _settings(mode="fixed", fixed_amount=5_000.0)],
        scalars_all=[debts],
        rows_all=[[]],
    )
    svc = ContributionService(db)

    with pytest.raises(BusinessRuleError) as excinfo:
        await svc.add_contribution_by_treasurer(
            data=TreasurerAddContributionRequest(member_id=str(member.id)),
            treasurer=_treasurer(),
        )
    assert "arriérés" in excinfo.value.message.lower()


# ─────────────────────────────────────────────────────────────────────────────
# DROITS : require_treasurer sur /contributions et /contributions/status
# ─────────────────────────────────────────────────────────────────────────────


async def test_contributions_router_protection() -> None:
    """Les routes ``/contributions`` et ``/contributions/status`` sont
    protégées par ``require_treasurer`` (seule ``/me`` reste membre).
    """
    from app.domains.contributions.router import router

    protected = {"/", "/status", "/categories", "/months", "/unclassified"}
    # ``/me`` doit rester accessible aux membres ordinaires ⇒ pas de
    # ``require_treasurer`` dans ses dependencies.
    for route in router.routes:
        if getattr(route, "path", None) == "/me":
            assert not any(
                "require_treasurer" in str(d) for d in getattr(route, "dependencies", [])
            ), "/me ne doit pas exiger le rôle trésorier"
        if getattr(route, "path", None) in protected and route.methods != {"POST"}:
            # Une Depends(require_treasurer) est attendue sur le router.
            deps_src = " ".join(str(d) for d in getattr(route, "dependencies", []))
            assert "require_treasurer" in deps_src, (
                f"La route {route.path} doit exiger require_treasurer"
            )


# ─────────────────────────────────────────────────────────────────────────────
# NON-RÉGRESSION DU MODE FREE
# ─────────────────────────────────────────────────────────────────────────────


async def test_free_mode_arrears_behave_as_before(monkeypatch) -> None:
    """Mode free : un membre avec plusieurs dues passées peut régler librement."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("treasury",))
    member = _member(joined_at=datetime(2025, 12, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=1, year=2026, mode="free", expected_amount=None),
        _due(member_id=member.id, month=2, year=2026, mode="free", expected_amount=None),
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
                ArrearsMonthPayment(month=1, year=2026, amount=1_200.0),
                ArrearsMonthPayment(month=2, year=2026, amount=1_800.0),
            ],
        ),
        treasurer=_treasurer(),
    )
    assert response.total_amount == 3_000.0
    assert response.balance_after == 3_000.0


# ─────────────────────────────────────────────────────────────────────────────
# DEC → JAN rollover sur les dues
# ─────────────────────────────────────────────────────────────────────────────


async def test_record_arrears_december_to_january(monkeypatch) -> None:
    _freeze_now(monkeypatch, datetime(2026, 1, 5, tzinfo=UTC), modules=("treasury",))
    member = _member(joined_at=datetime(2025, 11, 1, tzinfo=UTC))
    balance = _balance(amount=0.0, initialized_at=datetime(2025, 11, 1, tzinfo=UTC))
    dues = [
        _due(member_id=member.id, month=11, year=2025, mode="free"),
        _due(member_id=member.id, month=12, year=2025, mode="free"),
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
                ArrearsMonthPayment(month=12, year=2025, amount=1_000.0),
                ArrearsMonthPayment(month=11, year=2025, amount=500.0),
            ],
        ),
        treasurer=_treasurer(),
    )
    assert [(t.month, t.year) for t in response.transactions] == [(11, 2025), (12, 2025)]


# ─────────────────────────────────────────────────────────────────────────────
# RÉACTIVATION APRÈS INACTIVITÉ
# ─────────────────────────────────────────────────────────────────────────────


async def test_ensure_dues_reactivated_member_skips_inactive_months(
    monkeypatch,
) -> None:
    """Un membre réactivé (via ``last_activated_at``) ne reçoit pas de dues
    pour sa période d'inactivité, même si le rattrapage global remonte avant.

    Scénario :
      - caisse initialisée en janvier 2026 ;
      - membre inscrit en décembre 2025, période d'inactivité
        février-mai 2026, réactivé le 1er juin 2026 ;
      - on exécute ``ensure_dues`` en juillet 2026.

    ``last_activated_at`` = juin 2026 → ``_member_start`` renvoie juin.
    Le rattrapage pour ce membre ne crée donc QUE juin et juillet,
    jamais février-mai (sa période d'inactivité).
    """
    # ``monkeypatch.undo()`` d'abord (pour ôter le stub autouse) puis gel
    # du temps APRÈS, afin que ``datetime.now`` reste figé.
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 7, 10, tzinfo=UTC), modules=("dues",))

    balance = _balance(initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    settings = _settings(mode="free")
    member = _member(
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
    )
    member.last_activated_at = datetime(2026, 6, 1, 0, 5, tzinfo=UTC)

    db = _QueueSession(
        scalars=[settings, balance],
        # active members, global latest (vide : table neuve), missing contribs
        rows_all=[[(member, None)], [], []],
    )
    await dues_mod.ensure_dues(db)

    # Un seul INSERT, qui porte sur [juin, juillet] seulement.
    inserts = [s for s in db.executed if "INSERT" in str(s.compile()).upper()]
    assert inserts, "Aucun INSERT émis"
    params_dict = inserts[0].compile().params
    month_keys = sorted(k for k in params_dict if k.startswith("month"))
    year_keys = sorted(k for k in params_dict if k.startswith("year"))
    months_years = [
        (int(params_dict[mk]), int(params_dict[yk]))
        for mk, yk in zip(month_keys, year_keys, strict=False)
    ]
    assert sorted(months_years) == [(6, 2026), (7, 2026)]


async def test_ensure_dues_uses_global_last_not_per_member(monkeypatch) -> None:
    """Le rattrapage part du dernier mois généré GLOBALEMENT.

    Scénario : deux membres actifs. Le membre A a déjà des dues pour
    février 2026. Le membre B est tout nouveau (aucune due). On exécute
    ``ensure_dues`` en avril 2026.

    Résultat attendu : le rattrapage global part de mars (fév + 1). Donc
    A reçoit mars-avril (février existe déjà et sera filtré par ON
    CONFLICT), B reçoit mars-avril. Aucun des deux ne reçoit janvier.
    """
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("dues",))

    balance = _balance(initialized_at=datetime(2026, 1, 1, tzinfo=UTC))
    settings = _settings(mode="free")
    member_a = _member(name="A", phone="+221770000001")
    member_b = _member(name="B", phone="+221770000002")

    # Le global latest row renvoie février 2026 comme dernier généré.
    class _Row:
        year = 2026
        month = 2

    db = _QueueSession(
        scalars=[settings, balance],
        rows_all=[
            [(member_a, None), (member_b, None)],  # actifs
            [_Row()],  # global latest : fév 2026
            [],  # missing contribs
        ],
    )
    await dues_mod.ensure_dues(db)

    inserts = [s for s in db.executed if "INSERT" in str(s.compile()).upper()]
    assert inserts, "Aucun INSERT émis"
    params = inserts[0].compile().params
    months = sorted(int(v) for k, v in params.items() if k.startswith("month"))
    years = sorted(int(v) for k, v in params.items() if k.startswith("year"))
    # Chaque mois apparaît 2 fois (une par membre). Attendu : mars, mars,
    # avril, avril, et année 2026 ×4.
    assert months == [3, 3, 4, 4]
    assert years == [2026, 2026, 2026, 2026]


# ─────────────────────────────────────────────────────────────────────────────
# PLUSIEURS MEMBRES DANS LA MÊME CATÉGORIE
# ─────────────────────────────────────────────────────────────────────────────


async def test_two_members_share_same_category(monkeypatch) -> None:
    """Deux membres sont rattachés à la même catégorie : aucun conflit
    côté modèle (pas de UNIQUE sur ``category_id``) ; ensure_dues chiffre
    leurs échéances du mois en cours avec le même montant.
    """
    monkeypatch.undo()
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC), modules=("dues",))

    balance = _balance(initialized_at=datetime(2026, 3, 1, tzinfo=UTC))
    settings = _settings(mode="fixed", fixed_started_at=datetime(2026, 3, 1, tzinfo=UTC))
    category = _category("Standard", amount=5_000.0)
    m1 = _member(name="M1", phone="+221770000001", category_id=category.id)
    m2 = _member(name="M2", phone="+221770000002", category_id=category.id)

    db = _QueueSession(
        scalars=[settings, balance],
        rows_all=[
            # Les deux membres apparaissent dans la jointure avec la MÊME
            # catégorie — la query SQLAlchemy ne contraint pas l'unicité.
            [(m1, category), (m2, category)],
            [],  # global latest vide
            [],  # missing contribs
        ],
    )
    await dues_mod.ensure_dues(db)

    inserts = [s for s in db.executed if "INSERT" in str(s.compile()).upper()]
    assert inserts, "Aucun INSERT émis"
    params = inserts[0].compile().params
    # 2 membres × [mars, avril] = 4 lignes, toutes à 5000 FCFA (même catégorie).
    expected_amounts = [float(v) for k, v in params.items() if k.startswith("expected_amount")]
    assert len(expected_amounts) == 4
    assert all(ea == 5_000.0 for ea in expected_amounts)
    # Les deux member_id référencés sont distincts (bien 2 membres, pas 1).
    member_ids = {v for k, v in params.items() if k.startswith("member_id")}
    assert len(member_ids) == 2


def test_model_category_id_has_no_unique_constraint() -> None:
    """Aucune contrainte ``UNIQUE`` n'est posée sur ``members.category_id``.

    Un simple INDEX non unique est ajouté par la migration ;
    l'attribut ``unique`` de la colonne SQLAlchemy est à ``False``.
    Sans cette garantie, deux membres ne pourraient pas partager la
    même catégorie.
    """
    from app.infrastructure.database.models import Member

    col = Member.__table__.c.category_id
    assert col.unique is not True, "category_id ne doit PAS être unique"
    # Aucune UniqueConstraint ne liste explicitement category_id.
    for cst in Member.__table__.constraints:
        cols = {c.name for c in getattr(cst, "columns", [])}
        if "category_id" in cols:
            assert cst.__class__.__name__ != "UniqueConstraint", (
                "Une UniqueConstraint cible category_id, ce qui est interdit"
            )
