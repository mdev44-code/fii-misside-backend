"""Tests du mode du mois en cours pour ``GET /contributions/months`` et
``GET /contributions/months/{year}/{month}``.

Scénario principal : après un passage fixed → free, les lignes
``contribution_dues`` déjà payées conservent ``mode="fixed"`` en base.
Les deux endpoints doivent ignorer cet état et prendre le mode courant
de l'association pour le mois en cours — sans toucher aux lignes.

Un mois passé en fixe doit garder son attendu quel que soit le mode
actuel. La règle de détermination du mode est la même entre les deux
endpoints (fixed si au moins une échéance du mois est fixed).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select, text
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
# UNITAIRES — session FIFO
# ─────────────────────────────────────────────────────────────────────────────


def _freeze_now(monkeypatch, now: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)


def _settings(mode: str = "free") -> AssociationSettings:
    s = AssociationSettings(contribution_mode=mode, currency="XOF")
    s.id = uuid.uuid4()
    return s


def _member(name: str = "Alice", phone: str = "+221770000001") -> Member:
    m = Member(
        full_name=name,
        phone_number=phone,
        role=Role.MEMBER.value,
        status=MemberStatus.ACTIVE.value,
    )
    m.id = uuid.uuid4()
    m.joined_at = datetime(2026, 1, 1, tzinfo=UTC)
    m.created_at = m.joined_at
    return m


def _due(
    *,
    member_id: uuid.UUID,
    month: int,
    year: int,
    mode: str,
    expected_amount: float | None,
    category_id: uuid.UUID | None = None,
    category_name: str | None = None,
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
    amount: float,
    confirmed_at: datetime,
) -> Contribution:
    c = Contribution(
        member_id=member_id,
        contribution_month=month,
        contribution_year=year,
        status=ContributionStatus.CONFIRMED.value,
        amount=amount,
        contribution_mode="fixed",
    )
    c.id = uuid.uuid4()
    c.confirmed_at = confirmed_at
    c.created_at = confirmed_at
    c.updated_at = confirmed_at
    return c


class _QueueSession:
    """Mock de session FIFO — ``scalars`` pour ``scalar_one_or_none``,
    ``rows_all`` pour ``result.all()``, ``scalars_all`` pour
    ``scalars().all()``. Chaque pop consomme une entrée.
    """

    def __init__(
        self,
        *,
        scalars: list | None = None,
        rows_all: list | None = None,
        scalars_all: list | None = None,
    ) -> None:
        self._scalars = list(scalars or [])
        self._rows_all = list(rows_all or [])
        self._scalars_all = list(scalars_all or [])

    async def execute(self, _stmt):
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(
            side_effect=lambda: self._scalars.pop(0) if self._scalars else None
        )
        result.all = MagicMock(
            side_effect=lambda: self._rows_all.pop(0) if self._rows_all else []
        )

        def _scalars():
            proxy = MagicMock()
            proxy.all = MagicMock(
                side_effect=lambda: self._scalars_all.pop(0) if self._scalars_all else []
            )
            return proxy

        result.scalars = MagicMock(side_effect=_scalars)
        return result


async def test_list_months_current_month_hides_expected_in_free_mode(monkeypatch) -> None:
    """Mode courant libre : le mois en cours ne doit pas remonter d'attendu,
    même si une échéance payée conserve ``mode="fixed"`` en base.
    """
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now(monkeypatch, now)

    db = _QueueSession(
        # ensure_dues est stubé par conftest → premier execute = months_rows
        rows_all=[
            # 1. months_rows.all() — (year, month, mode)
            [
                (2026, 1, "fixed"),
                (2026, 2, "fixed"),
                # Le mois en cours a une ligne "fixed" (paiement figé) ...
                (2026, 3, "fixed"),
                # ... et des lignes "free" (générées après le switch).
                (2026, 3, "free"),
            ],
            # 2. total_counts_rows.all()
            [
                (2026, 1, 2),
                (2026, 2, 2),
                (2026, 3, 2),
            ],
            # 3. paid_rows.all() — (year, month, count, sum)
            [
                (2026, 3, 1, 5_000.0),
            ],
            # 4. expected_rows.all() — (year, month, sum, non_null_count)
            [
                (2026, 1, 10_000.0, 2),
                (2026, 2, 10_000.0, 2),
                # Un seul expected non-null (le payé), l'autre ligne est free.
                (2026, 3, 5_000.0, 1),
            ],
        ],
        # 2bis — AssociationSettings (après months_rows, avant les comptes)
        scalars=[_settings(mode="free")],
    )
    svc = ContributionService(db)
    response = await svc.list_months()

    by_key = {(m.month, m.year): m for m in response.months}
    # Mois en cours : expected=null (mode courant = free), le paiement est
    # bien comptabilisé.
    march = by_key[(3, 2026)]
    assert march.is_current is True
    assert march.expected is None
    assert march.collected == 5_000.0
    assert march.paid_count == 1
    # Mois passés : attendus conservés.
    assert by_key[(1, 2026)].expected == 10_000.0
    assert by_key[(2, 2026)].expected == 10_000.0


async def test_list_months_past_fixed_month_keeps_expected(monkeypatch) -> None:
    """Un mois passé en fixe garde son ``expected``, même si l'asso est
    aujourd'hui en libre.
    """
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now(monkeypatch, now)

    db = _QueueSession(
        rows_all=[
            [(2026, 2, "fixed"), (2026, 3, "free")],
            [(2026, 2, 3), (2026, 3, 3)],
            [],
            [(2026, 2, 15_000.0, 3), (2026, 3, None, 0)],
        ],
        scalars=[_settings(mode="free")],
    )
    svc = ContributionService(db)
    response = await svc.list_months()

    by_key = {(m.month, m.year): m for m in response.months}
    assert by_key[(2, 2026)].expected == 15_000.0
    assert by_key[(3, 2026)].expected is None
    # Ordre : plus récent en tête.
    assert [(m.month, m.year) for m in response.months] == [(3, 2026), (2, 2026)]


async def test_get_month_detail_current_month_free_hides_expected(monkeypatch) -> None:
    """Détail du mois en cours en mode libre : mode="free", expected=null,
    et chaque membre a ``expected_amount``, ``category_id``, ``category_name``
    à null, même pour celui qui a payé en fixe.
    """
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now(monkeypatch, now)

    alice = _member(name="Alice", phone="+221770000001")
    bob = _member(name="Bob", phone="+221770000002")
    cat_id = uuid.uuid4()
    # Alice a payé en fixe : sa ligne conserve mode="fixed", expected=5000.
    due_alice = _due(
        member_id=alice.id,
        month=3,
        year=2026,
        mode="fixed",
        expected_amount=5_000.0,
        category_id=cat_id,
        category_name="Standard",
    )
    # Bob est passé en free (ligne reset par ``refresh_all_current_fixed_dues``).
    due_bob = _due(
        member_id=bob.id,
        month=3,
        year=2026,
        mode="free",
        expected_amount=None,
    )
    paid_alice = _contribution(
        member_id=alice.id,
        month=3,
        year=2026,
        amount=5_000.0,
        confirmed_at=datetime(2026, 3, 5, tzinfo=UTC),
    )

    db = _QueueSession(
        rows_all=[[(due_alice, alice), (due_bob, bob)]],
        scalars_all=[[paid_alice]],
        scalars=[_settings(mode="free")],
    )
    svc = ContributionService(db)
    detail = await svc.get_month_detail(2026, 3)

    assert detail.is_current is True
    assert detail.mode == "free"
    assert detail.expected is None
    assert len(detail.members) == 2
    by_id = {m.member_id: m for m in detail.members}
    alice_entry = by_id[str(alice.id)]
    assert alice_entry.expected_amount is None
    assert alice_entry.category_id is None
    assert alice_entry.category_name is None
    # Le paiement reste visible — c'est seulement l'attendu qui disparaît.
    assert alice_entry.status == "paid"
    assert alice_entry.paid_amount == 5_000.0
    bob_entry = by_id[str(bob.id)]
    assert bob_entry.expected_amount is None
    assert bob_entry.category_id is None
    assert bob_entry.status == "pending"
    assert detail.collected == 5_000.0
    assert detail.paid_count == 1


async def test_get_month_detail_past_fixed_month_keeps_expected(monkeypatch) -> None:
    """Détail d'un mois passé en fixe : mode="fixed", expected non-null,
    chaque membre garde son attendu et sa catégorie, quel que soit le
    mode courant.
    """
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now(monkeypatch, now)

    alice = _member(name="Alice", phone="+221770000001")
    cat_id = uuid.uuid4()
    due = _due(
        member_id=alice.id,
        month=2,
        year=2026,
        mode="fixed",
        expected_amount=5_000.0,
        category_id=cat_id,
        category_name="Standard",
    )
    db = _QueueSession(
        rows_all=[[(due, alice)]],
        scalars_all=[[]],
        # Jamais consulté pour un mois passé.
        scalars=[],
    )
    svc = ContributionService(db)
    detail = await svc.get_month_detail(2026, 2)

    assert detail.is_current is False
    assert detail.mode == "fixed"
    assert detail.expected == 5_000.0
    assert len(detail.members) == 1
    entry = detail.members[0]
    assert entry.expected_amount == 5_000.0
    assert entry.category_id == str(cat_id)
    assert entry.category_name == "Standard"


# ─────────────────────────────────────────────────────────────────────────────
# INTÉGRATION PostgreSQL — bout-en-bout
# ─────────────────────────────────────────────────────────────────────────────


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pg_only = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL non défini — tests d'intégration désactivés.",
)


@pytest.fixture
async def session(monkeypatch) -> AsyncIterator[AsyncSession]:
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


def _freeze_now_pg(monkeypatch, now: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)


async def _seed_fixed_mode_with_paid_current_then_switch_to_free(
    session: AsyncSession,
    *,
    now: datetime,
) -> tuple[Member, ContributionCategory, Member]:
    """Caisse initialisée en fixe, un membre classé a payé le mois en
    cours, puis l'asso repasse en libre. L'échéance payée garde
    ``mode="fixed"`` et ``expected_amount != NULL``.
    """
    treasurer = Member(
        full_name="Trésorier",
        phone_number="+221770000099",
        role=Role.TREASURER.value,
        status=MemberStatus.ACTIVE.value,
    )
    treasurer.id = uuid.uuid4()
    session.add(treasurer)
    await session.flush()

    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()

    settings = AssociationSettings(contribution_mode="fixed", currency="XOF")
    settings.fixed_mode_started_at = datetime(2026, 1, 1, tzinfo=UTC)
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
    alice.category_id = cat.id
    session.add(alice)
    await session.commit()

    # Première génération d'échéances (jan..mois en cours) en fixed.
    svc = ContributionService(session)
    await svc.list_months()
    await session.commit()

    # Alice paie le mois en cours en fixed.
    paid = Contribution(
        member_id=alice.id,
        contribution_month=now.month,
        contribution_year=now.year,
        status=ContributionStatus.CONFIRMED.value,
        amount=5_000.0,
        contribution_mode="fixed",
        expected_amount=5_000.0,
        confirmed_at=datetime(now.year, now.month, 5, tzinfo=UTC),
    )
    session.add(paid)
    await session.commit()

    # L'asso bascule en libre : ``refresh_all_current_fixed_dues`` ne
    # touche pas la ligne d'Alice (déjà payée).
    from app.domains.contributions.schemas import UpdateAssociationSettingsRequest

    await svc.update_settings(
        data=UpdateAssociationSettingsRequest(contribution_mode="free"),
        updated_by=treasurer,
    )
    await session.commit()
    return alice, cat, treasurer


@pg_only
async def test_pg_list_months_current_hides_expected_after_switch_to_free(
    session,
    monkeypatch,
) -> None:
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now_pg(monkeypatch, now)

    alice, _cat, _treasurer = await _seed_fixed_mode_with_paid_current_then_switch_to_free(
        session, now=now
    )

    # La ligne payée reste bien ``fixed`` en base.
    raw = await session.execute(
        select(ContributionDue).where(
            ContributionDue.member_id == alice.id,
            ContributionDue.month == 3,
            ContributionDue.year == 2026,
        )
    )
    due_paid = raw.scalar_one()
    assert due_paid.mode == "fixed"
    assert due_paid.expected_amount is not None

    svc = ContributionService(session)
    response = await svc.list_months()

    current = next(m for m in response.months if m.is_current)
    assert (current.month, current.year) == (3, 2026)
    assert current.expected is None
    assert current.collected == 5_000.0
    assert current.paid_count == 1


@pg_only
async def test_pg_get_month_detail_current_free_after_switch(
    session,
    monkeypatch,
) -> None:
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now_pg(monkeypatch, now)

    alice, _cat, _treasurer = await _seed_fixed_mode_with_paid_current_then_switch_to_free(
        session, now=now
    )

    svc = ContributionService(session)
    detail = await svc.get_month_detail(2026, 3)

    assert detail.is_current is True
    assert detail.mode == "free"
    assert detail.expected is None
    assert len(detail.members) == 1
    member_entry = detail.members[0]
    assert member_entry.member_id == str(alice.id)
    assert member_entry.expected_amount is None
    assert member_entry.category_id is None
    assert member_entry.category_name is None
    assert member_entry.status == "paid"
    assert member_entry.paid_amount == 5_000.0
    assert detail.collected == 5_000.0
    assert detail.paid_count == 1


@pg_only
async def test_pg_list_months_past_fixed_month_keeps_expected(
    session,
    monkeypatch,
) -> None:
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now_pg(monkeypatch, now)

    await _seed_fixed_mode_with_paid_current_then_switch_to_free(session, now=now)

    svc = ContributionService(session)
    response = await svc.list_months()

    # Janvier / février sont restés en fixe.
    jan = next(m for m in response.months if (m.month, m.year) == (1, 2026))
    assert jan.expected == 5_000.0
    feb = next(m for m in response.months if (m.month, m.year) == (2, 2026))
    assert feb.expected == 5_000.0


@pg_only
async def test_pg_get_month_detail_past_fixed_month_keeps_expected(
    session,
    monkeypatch,
) -> None:
    now = datetime(2026, 3, 10, tzinfo=UTC)
    _freeze_now_pg(monkeypatch, now)

    alice, cat, _treasurer = await _seed_fixed_mode_with_paid_current_then_switch_to_free(
        session, now=now
    )

    svc = ContributionService(session)
    detail = await svc.get_month_detail(2026, 2)

    assert detail.is_current is False
    assert detail.mode == "fixed"
    assert detail.expected == 5_000.0
    assert len(detail.members) == 1
    member_entry = detail.members[0]
    assert member_entry.member_id == str(alice.id)
    assert member_entry.expected_amount == 5_000.0
    assert member_entry.category_id == str(cat.id)
    assert member_entry.category_name == cat.name
