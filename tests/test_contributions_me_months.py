"""Tests de ``GET /contributions/me/months``.

Couvre :
- unitaires : statuts (paid / pending / unpaid), ``paid_late``, tri du plus
  récent au plus ancien, mode libre, exposition de ``category_name`` ;
- intégration PostgreSQL : isolation entre deux membres (chacun ne voit
  que SES mois), tri et statuts bout-en-bout.

Le routeur ne reçoit aucun paramètre permettant de viser un autre membre :
on vérifie aussi, côté structure, que la route n'expose aucun query
parameter de ``member_id``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domains.contributions.service import ContributionService
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionCategory,
    ContributionDue,
    Member,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus, Role

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques minimales partagées (copies locales — on ne force pas un couplage
# inter-fichiers de tests)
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
    d = ContributionDue(member_id=member_id, month=month, year=year, mode=mode)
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
    amount: float | None = 5_000.0,
    confirmed_at: datetime | None = None,
    contribution_mode: str = "fixed",
) -> Contribution:
    c = Contribution(
        member_id=member_id,
        contribution_month=month,
        contribution_year=year,
        status=status,
        amount=amount,
        contribution_mode=contribution_mode,
    )
    c.id = uuid.uuid4()
    c.confirmed_at = confirmed_at
    c.created_at = datetime(year, month, 5, tzinfo=UTC)
    c.updated_at = c.created_at
    return c


def _freeze_now(monkeypatch, now: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)


# ─────────────────────────────────────────────────────────────────────────────
# Mock session FIFO (identique dans l'esprit à celui de
# ``test_contribution_categories.py`` mais autonome).
# ─────────────────────────────────────────────────────────────────────────────


class _QueueSession:
    def __init__(
        self,
        *,
        scalars: list | None = None,
        scalars_all: list | None = None,
    ) -> None:
        self._scalars = list(scalars or [])
        self._scalars_all = list(scalars_all or [])

    async def execute(self, _stmt):
        from unittest.mock import MagicMock

        result = MagicMock()
        result.scalar_one_or_none = MagicMock(
            side_effect=lambda: self._scalars.pop(0) if self._scalars else None
        )
        result.scalar_one = MagicMock(
            side_effect=lambda: self._scalars.pop(0) if self._scalars else 0
        )

        def _scalars():
            proxy = MagicMock()
            proxy.all = MagicMock(
                side_effect=lambda: self._scalars_all.pop(0) if self._scalars_all else []
            )
            return proxy

        result.scalars = MagicMock(side_effect=_scalars)
        return result


# ─────────────────────────────────────────────────────────────────────────────
# UNITAIRES
# ─────────────────────────────────────────────────────────────────────────────


async def test_me_months_statuses_paid_pending_unpaid(monkeypatch) -> None:
    """3 mois : janvier payé, février impayé passé, mars (courant) en attente."""
    _freeze_now(monkeypatch, datetime(2026, 3, 10, tzinfo=UTC))

    cat_id = uuid.uuid4()
    m = _member(category_id=cat_id)
    dues = [
        _due(member_id=m.id, month=1, year=2026, category_id=cat_id),
        _due(member_id=m.id, month=2, year=2026, category_id=cat_id),
        _due(member_id=m.id, month=3, year=2026, category_id=cat_id),
    ]
    contribs = [
        _contribution(
            member_id=m.id,
            month=1,
            year=2026,
            amount=5_000.0,
            confirmed_at=datetime(2026, 1, 20, tzinfo=UTC),
        ),
    ]

    db = _QueueSession(
        scalars=["Standard"],
        scalars_all=[dues, contribs],
    )
    svc = ContributionService(db)
    response = await svc.get_my_months(m)

    assert response.category_name == "Standard"
    # Tri du plus récent au plus ancien.
    assert [(e.month, e.year) for e in response.months] == [
        (3, 2026),
        (2, 2026),
        (1, 2026),
    ]
    # Statuts correspondants : mars en cours (pending), février passé (unpaid),
    # janvier payé.
    assert [e.status for e in response.months] == ["pending", "unpaid", "paid"]
    # is_current est vrai UNIQUEMENT pour mars.
    assert [e.is_current for e in response.months] == [True, False, False]
    # paid_amount présent uniquement pour le mois payé.
    assert [e.paid_amount for e in response.months] == [None, None, 5_000.0]
    # paid_late à False partout (janvier confirmé le 20 janvier).
    assert all(e.paid_late is False for e in response.months)


async def test_me_months_paid_late_is_true_when_confirmed_after_end_of_month(
    monkeypatch,
) -> None:
    """Confirmation d'un mois en février pour janvier → paid_late=True."""
    _freeze_now(monkeypatch, datetime(2026, 3, 10, tzinfo=UTC))

    cat_id = uuid.uuid4()
    m = _member(category_id=cat_id)
    dues = [_due(member_id=m.id, month=1, year=2026, category_id=cat_id)]
    contribs = [
        _contribution(
            member_id=m.id,
            month=1,
            year=2026,
            amount=5_000.0,
            # Confirmée APRÈS la fin du mois (février) → paid_late.
            confirmed_at=datetime(2026, 2, 5, tzinfo=UTC),
        ),
    ]
    db = _QueueSession(
        scalars=["Standard"],
        scalars_all=[dues, contribs],
    )
    svc = ContributionService(db)
    response = await svc.get_my_months(m)
    assert len(response.months) == 1
    entry = response.months[0]
    assert entry.status == "paid"
    assert entry.paid_late is True


async def test_me_months_free_mode_exposes_null_expected(monkeypatch) -> None:
    """Mode libre : ``expected_amount`` est null, ``mode`` = ``free``."""
    _freeze_now(monkeypatch, datetime(2026, 3, 10, tzinfo=UTC))

    m = _member(category_id=None)
    dues = [
        _due(
            member_id=m.id,
            month=3,
            year=2026,
            mode="free",
            expected_amount=None,
            category_id=None,
            category_name=None,
        ),
        _due(
            member_id=m.id,
            month=2,
            year=2026,
            mode="free",
            expected_amount=None,
            category_id=None,
            category_name=None,
        ),
    ]
    db = _QueueSession(scalars=[], scalars_all=[dues, []])  # pas de catégorie
    svc = ContributionService(db)
    response = await svc.get_my_months(m)
    assert response.category_name is None
    assert all(e.mode == "free" for e in response.months)
    assert all(e.expected_amount is None for e in response.months)
    assert response.months[0].status == "pending"  # mars en cours
    assert response.months[1].status == "unpaid"


async def test_me_months_route_has_no_member_id_parameter() -> None:
    """La route ``GET /me/months`` n'expose AUCUN paramètre permettant
    de viser un autre membre : seul le membre connecté est visé.
    """
    from fastapi.routing import APIRoute

    from app.domains.contributions.router import router

    route = next(
        r
        for r in router.routes
        if isinstance(r, APIRoute) and r.path == "/me/months" and "GET" in r.methods
    )
    # Aucun paramètre de requête nommé ``member_id`` (ou qui lui ressemble)
    # ne doit apparaître dans la signature de l'endpoint.
    param_names = {p.name for p in route.dependant.query_params}
    assert "member_id" not in param_names
    # Aucun path param non plus (la route est strictement ``/me/months``).
    assert not route.dependant.path_params


# ─────────────────────────────────────────────────────────────────────────────
# INTÉGRATION PostgreSQL
# ─────────────────────────────────────────────────────────────────────────────


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pg_only = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL non défini — tests d'intégration désactivés.",
)


@pytest.fixture
async def session(monkeypatch) -> AsyncIterator[AsyncSession]:
    """Engine + session dédiés PAR TEST (même recette que
    ``test_integration_dues_postgres.py``).
    """
    assert TEST_DATABASE_URL, "TEST_DATABASE_URL requis"
    if "test" not in TEST_DATABASE_URL.lower():
        pytest.skip(
            "TEST_DATABASE_URL doit pointer sur une base de TEST dédiée (nom contenant « test »)."
        )

    monkeypatch.undo()

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE contribution_dues, contributions,"
                    " contribution_categories, transactions, audit_logs,"
                    " broadcast_reads, broadcast_notifications,"
                    " family_members, families, notifications,"
                    " treasury_balance, association_settings, members"
                    " RESTART IDENTITY CASCADE"
                )
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as s:
            yield s
            await s.rollback()
    finally:
        await engine.dispose()


async def _seed_fixed_treasury(
    session: AsyncSession,
    *,
    now_year: int,
    now_month: int,
) -> None:
    treasurer = Member(
        full_name="Trésorier",
        phone_number="+221770000099",
        role=Role.TREASURER.value,
        status=MemberStatus.ACTIVE.value,
    )
    treasurer.id = uuid.uuid4()
    session.add(treasurer)
    await session.flush()

    settings = AssociationSettings(contribution_mode="fixed", currency="XOF")
    settings.fixed_mode_started_at = datetime(now_year, 1, 1, tzinfo=UTC)
    session.add(settings)

    balance = TreasuryBalance(balance=0, initial_balance=0)
    balance.initialized_at = datetime(now_year, 1, 1, tzinfo=UTC)
    balance.initialized_by = treasurer.id
    session.add(balance)
    await session.flush()


@pg_only
async def test_me_months_isolation_between_members(session, monkeypatch) -> None:
    """Deux membres distincts : chacun ne voit que SES propres mois."""
    now = datetime(2026, 4, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)

    await _seed_fixed_treasury(session, now_year=2026, now_month=4)
    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()

    alice = Member(
        full_name="Alice",
        phone_number="+221770000001",
        role=Role.MEMBER.value,
        status=MemberStatus.ACTIVE.value,
    )
    alice.id = uuid.uuid4()
    alice.joined_at = datetime(2026, 1, 1, tzinfo=UTC)
    alice.category_id = cat.id
    bob = Member(
        full_name="Bob",
        phone_number="+221770000002",
        role=Role.MEMBER.value,
        status=MemberStatus.ACTIVE.value,
    )
    bob.id = uuid.uuid4()
    bob.joined_at = datetime(2026, 3, 1, tzinfo=UTC)  # inscrit plus tard
    bob.category_id = cat.id
    session.add_all([alice, bob])
    await session.commit()

    # ensure_dues (appelé par get_my_months) crée les échéances.
    svc = ContributionService(session)
    alice_response = await svc.get_my_months(alice)
    bob_response = await svc.get_my_months(bob)
    await session.commit()

    alice_months = {(e.month, e.year) for e in alice_response.months}
    bob_months = {(e.month, e.year) for e in bob_response.months}

    # Alice a jan..avril (4 mois), Bob a mars + avril (2 mois).
    assert alice_months == {(1, 2026), (2, 2026), (3, 2026), (4, 2026)}
    assert bob_months == {(3, 2026), (4, 2026)}
    # Aucun chevauchement forcé : les mois de Bob sont inclus dans ceux
    # d'Alice (par construction), mais chaque appel ne renvoie QUE le
    # périmètre du membre demandé — c'est la garantie d'isolation.
    assert len(alice_response.months) == 4
    assert len(bob_response.months) == 2


@pg_only
async def test_me_months_statuses_and_paid_late_end_to_end(session, monkeypatch) -> None:
    """Scénario complet : janvier payé à l'heure, février payé en retard,
    mars (courant) non payé. Tri du plus récent au plus ancien, et
    ``paid_late`` correctement positionné.
    """
    now = datetime(2026, 3, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)

    await _seed_fixed_treasury(session, now_year=2026, now_month=3)
    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()
    alice = Member(
        full_name="Alice",
        phone_number="+221770000001",
        role=Role.MEMBER.value,
        status=MemberStatus.ACTIVE.value,
    )
    alice.id = uuid.uuid4()
    alice.joined_at = datetime(2026, 1, 1, tzinfo=UTC)
    alice.category_id = cat.id
    session.add(alice)
    await session.commit()

    # Cotisations manuelles — on contourne le service pour contrôler
    # précisément ``confirmed_at``.
    c_jan = Contribution(
        member_id=alice.id,
        contribution_month=1,
        contribution_year=2026,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
        contribution_mode="fixed",
        confirmed_at=datetime(2026, 1, 20, tzinfo=UTC),  # à l'heure
    )
    c_feb = Contribution(
        member_id=alice.id,
        contribution_month=2,
        contribution_year=2026,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
        contribution_mode="fixed",
        confirmed_at=datetime(2026, 3, 2, tzinfo=UTC),  # en retard (mars)
    )
    session.add_all([c_jan, c_feb])
    await session.commit()

    svc = ContributionService(session)
    response = await svc.get_my_months(alice)
    await session.commit()

    # Ordre : mars → février → janvier.
    assert [(e.month, e.year) for e in response.months] == [
        (3, 2026),
        (2, 2026),
        (1, 2026),
    ]
    # Statuts.
    statuses = [e.status for e in response.months]
    assert statuses == ["pending", "paid", "paid"]
    # paid_late : seul février est en retard.
    assert [e.paid_late for e in response.months] == [False, True, False]
    # is_current : seulement mars.
    assert [e.is_current for e in response.months] == [True, False, False]
    # paid_amount : null pour mars, 5000 pour les deux autres.
    assert [e.paid_amount for e in response.months] == [None, 5_000.0, 5_000.0]
    # category_name actuel bien exposé.
    assert response.category_name == "Standard"


@pg_only
async def test_me_months_free_mode_end_to_end(session, monkeypatch) -> None:
    """Mode libre : mode=free, expected_amount=null partout."""
    now = datetime(2026, 3, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)

    # Caisse initialisée, mode free, pas de catégorie.
    treasurer = Member(
        full_name="Trésorier",
        phone_number="+221770000099",
        role=Role.TREASURER.value,
        status=MemberStatus.ACTIVE.value,
    )
    treasurer.id = uuid.uuid4()
    session.add(treasurer)
    await session.flush()
    settings = AssociationSettings(contribution_mode="free", currency="XOF")
    session.add(settings)
    balance = TreasuryBalance(balance=0, initial_balance=0)
    balance.initialized_at = datetime(2026, 1, 1, tzinfo=UTC)
    balance.initialized_by = treasurer.id
    session.add(balance)
    await session.flush()

    alice = Member(
        full_name="Alice",
        phone_number="+221770000001",
        role=Role.MEMBER.value,
        status=MemberStatus.ACTIVE.value,
    )
    alice.id = uuid.uuid4()
    alice.joined_at = datetime(2026, 1, 1, tzinfo=UTC)
    session.add(alice)
    await session.commit()

    svc = ContributionService(session)
    response = await svc.get_my_months(alice)
    await session.commit()

    assert response.category_name is None
    assert len(response.months) == 3  # jan, fév, mars
    assert all(e.mode == "free" for e in response.months)
    assert all(e.expected_amount is None for e in response.months)
    # Aucun paiement : mars pending, fév/jan unpaid.
    assert [e.status for e in response.months] == ["pending", "unpaid", "unpaid"]
