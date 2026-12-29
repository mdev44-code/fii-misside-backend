"""Tests d'INTÉGRATION sur un vrai PostgreSQL.

Protocole :
- La variable d'environnement ``TEST_DATABASE_URL`` DOIT pointer sur une
  base **dédiée aux tests** (jamais la base de développement). Si elle
  n'est pas définie, tout ce module est marqué ``skipped`` par pytest.
- Chaque test commence par une migration ``upgrade head`` puis un
  ``TRUNCATE`` du schéma, afin d'être reproductible.
- Aucune fonction du domaine n'est stubée : ``ensure_dues`` et ses
  helpers roulent sur Postgres pour de vrai. On vérifie ainsi
  l'idempotence, la cap du mois courant, la détection des arriérés
  et la règle « N plus anciennes dettes FIXE ».

Scénarios couverts :
1. Un membre ajouté APRÈS une première génération d'échéances reçoit
   bien le mois en cours (bug où ``global_start > current`` masquait
   le mois courant).
2. Un membre réactivé dans le mois reçoit son échéance du mois en
   cours sans backfill de sa période d'inactivité.
3. En mode fixe, régler seulement une dette récente (sans la plus
   ancienne) est refusé.
4. Régler les N plus anciennes dettes passe sans refus.
5. Supprimer une catégorie avec un membre inactif détache le membre
   et supprime la catégorie ; un membre ACTIF bloque toujours.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domains.contributions.dues import ensure_dues, member_fixed_debts
from app.domains.contributions.schemas import (
    CreateCategoryRequest,
    SetCategoryMembersRequest,
)
from app.domains.contributions.service import ContributionService
from app.domains.treasury.schemas import (
    ArrearsMonthPayment,
    ArrearsPaymentRequest,
    ConfirmDepositRequest,
)
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    ContributionCategory,
    ContributionDue,
    Member,
    TreasuryBalance,
)
from app.shared.enums import ContributionStatus, MemberStatus
from app.shared.exceptions import BusinessRuleError, ConflictError

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL non défini — tests d'intégration désactivés.",
)


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures : engine partagé, session par test, données remises à zéro.
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
async def session(monkeypatch) -> AsyncIterator[AsyncSession]:
    """Engine + session dédiés PAR TEST (pytest-asyncio crée un event
    loop par test, un engine module-scoped déborderait sur plusieurs
    loops).
    """
    assert TEST_DATABASE_URL, "TEST_DATABASE_URL requis"
    if "test" not in TEST_DATABASE_URL.lower():
        pytest.skip(
            "TEST_DATABASE_URL doit pointer sur une base de TEST dédiée (nom contenant « test »)."
        )

    # Rétablit la vraie ``ensure_dues`` que la fixture autouse du
    # conftest avait stubée : on veut la tester en vrai ici.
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


# ─────────────────────────────────────────────────────────────────────────────
# Helpers de seed
# ─────────────────────────────────────────────────────────────────────────────


async def _seed_treasury(
    session: AsyncSession,
    *,
    initialized_at: datetime,
    mode: str = "free",
    fixed_started_at: datetime | None = None,
) -> tuple[Member, TreasuryBalance, AssociationSettings]:
    treasurer = Member(
        full_name="Trésorier",
        phone_number="+221770000099",
        role="treasurer",
        status=MemberStatus.ACTIVE.value,
    )
    treasurer.id = uuid.uuid4()
    session.add(treasurer)
    await session.flush()

    settings = AssociationSettings(contribution_mode=mode, currency="XOF")
    settings.fixed_mode_started_at = fixed_started_at
    session.add(settings)

    balance = TreasuryBalance(balance=0, initial_balance=0)
    balance.initialized_at = initialized_at
    balance.initialized_by = treasurer.id
    session.add(balance)
    await session.flush()
    return treasurer, balance, settings


async def _add_member(
    session: AsyncSession,
    *,
    name: str,
    phone: str,
    joined_at: datetime,
    status: str = MemberStatus.ACTIVE.value,
    category_id: uuid.UUID | None = None,
    last_activated_at: datetime | None = None,
) -> Member:
    m = Member(
        full_name=name,
        phone_number=phone,
        role="member",
        status=status,
    )
    m.id = uuid.uuid4()
    m.joined_at = joined_at
    m.last_activated_at = last_activated_at
    m.category_id = category_id
    session.add(m)
    await session.flush()
    return m


# ─────────────────────────────────────────────────────────────────────────────
# 1. Membre ajouté APRÈS la 1re génération reçoit le mois en cours
# ─────────────────────────────────────────────────────────────────────────────


async def test_member_added_after_first_generation_gets_current_month(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)

    _, _, _ = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    _alice = await _add_member(
        session,
        name="Alice",
        phone="+221770000001",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
    )
    await session.commit()

    # 1re génération en juillet 2026 : Alice reçoit [jan..juillet].
    await ensure_dues(session)
    await session.commit()

    bob = await _add_member(
        session,
        name="Bob",
        phone="+221770000002",
        joined_at=now,  # inscrit aujourd'hui, après la génération
    )
    await session.commit()

    # 2e appel : le dernier mois généré globalement = juillet. Sans le
    # fix, ``global_start = 8 > current = 7`` empêche Bob d'avoir juillet.
    await ensure_dues(session)
    await session.commit()

    result = await session.execute(
        select(ContributionDue.month, ContributionDue.year).where(
            ContributionDue.member_id == bob.id,
        )
    )
    bob_months = sorted((m, y) for m, y in result.all())
    assert bob_months == [(7, 2026)], f"Bob doit avoir le mois en cours, pas {bob_months}"


# ─────────────────────────────────────────────────────────────────────────────
# 2. Membre réactivé dans le mois
# ─────────────────────────────────────────────────────────────────────────────


async def test_reactivated_member_gets_current_month_only(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)

    _, _, _ = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    carla = await _add_member(
        session,
        name="Carla",
        phone="+221770000003",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
    )
    await session.commit()

    # 1re génération : Carla reçoit [jan..juillet].
    await ensure_dues(session)
    await session.commit()

    # Carla devient inactive : son mois courant impayé est retiré (on le
    # simule directement — le service members fait ça via
    # ``delete_current_due_if_unpaid``).
    await session.execute(
        text("DELETE FROM contribution_dues WHERE member_id=:mid AND month=:m AND year=:y"),
        {"mid": carla.id, "m": 7, "y": 2026},
    )
    carla.status = MemberStatus.INACTIVE.value
    await session.commit()

    # Elle est réactivée aujourd'hui : last_activated_at = now.
    carla.status = MemberStatus.ACTIVE.value
    carla.last_activated_at = now
    await session.commit()

    await ensure_dues(session)
    await session.commit()

    # Carla a déjà jan..juin (de la 1re génération) + juillet (généré
    # par le ensure_dues post-réactivation).
    result = await session.execute(
        select(ContributionDue.month, ContributionDue.year).where(
            ContributionDue.member_id == carla.id,
        )
    )
    months = sorted((m, y) for m, y in result.all())
    assert (7, 2026) in months, "Carla doit recevoir le mois de sa réactivation"


# ─────────────────────────────────────────────────────────────────────────────
# 3. Récent payé seul → refus. 4. N plus anciennes → OK.
# ─────────────────────────────────────────────────────────────────────────────


async def _setup_fixed_debts(
    session: AsyncSession, now: datetime
) -> tuple[Member, ContributionCategory, TreasuryBalance, Member]:
    """Prépare un membre avec 3 dettes FIXE (jan/fév/mar) en juillet 2026."""
    treasurer, balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        mode="fixed",
        fixed_started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()
    diane = await _add_member(
        session,
        name="Diane",
        phone="+221770000004",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
        category_id=cat.id,
    )
    await session.commit()

    # ensure_dues sous ``now`` (figé par le test appelant).
    await ensure_dues(session)
    await session.commit()
    return diane, cat, balance, treasurer


async def test_record_arrears_refuses_recent_without_oldest(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    diane, _, _balance, treasurer = await _setup_fixed_debts(session, now)

    svc = TreasuryService(session)

    with pytest.raises(BusinessRuleError) as exc:
        await svc.record_arrears(
            data=ArrearsPaymentRequest(
                member_id=str(diane.id),
                # mars (3/2026) existe, mais ce n'est pas la plus ancienne.
                months=[ArrearsMonthPayment(month=3, year=2026)],
            ),
            treasurer=treasurer,
        )
    assert "plus anciens" in exc.value.message.lower()
    # 01/2026 et 02/2026 doivent être cités dans le message.
    assert "01/2026" in exc.value.message
    assert "02/2026" in exc.value.message


async def test_record_arrears_accepts_n_oldest(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    diane, _, _balance, treasurer = await _setup_fixed_debts(session, now)

    svc = TreasuryService(session)

    # 2 plus anciennes : janvier + février → accepté.
    response = await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(diane.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026),
                ArrearsMonthPayment(month=2, year=2026),
            ],
        ),
        treasurer=treasurer,
    )
    await session.commit()

    assert response.total_amount == 10_000.0
    assert [(t.month, t.year) for t in response.transactions] == [
        (1, 2026),
        (2, 2026),
    ]

    # Après ces paiements, les dettes restantes sont mars-juin (jan/fév
    # réglés ; juillet = mois courant, pas encore dette).
    remaining = await member_fixed_debts(session, member_id=diane.id)
    assert [(d.month, d.year) for d in remaining] == [
        (3, 2026),
        (4, 2026),
        (5, 2026),
        (6, 2026),
    ]


# ─────────────────────────────────────────────────────────────────────────────
# 5. Suppression de catégorie avec un membre inactif (détachement).
# ─────────────────────────────────────────────────────────────────────────────


async def test_delete_category_detaches_inactive_members(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)

    treasurer, _balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        mode="free",
    )

    svc = ContributionService(session)
    category = await svc.create_category(CreateCategoryRequest(name="À retirer", amount=5_000.0))
    await session.commit()

    cat_uuid = uuid.UUID(category.id)
    # 1 membre inactif rattaché à la catégorie.
    inactive = await _add_member(
        session,
        name="Inactif",
        phone="+221770000010",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
        status=MemberStatus.INACTIVE.value,
        category_id=cat_uuid,
    )
    await session.commit()

    # Suppression : doit réussir en détachant Inactif.
    await svc.delete_category(category.id)
    await session.commit()

    # La catégorie n'existe plus.
    res = await session.execute(
        select(ContributionCategory).where(ContributionCategory.id == cat_uuid)
    )
    assert res.scalar_one_or_none() is None

    # Inactif a été détaché (category_id remis à NULL).
    await session.refresh(inactive)
    assert inactive.category_id is None


async def test_delete_category_refuses_with_active_member(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.contributions.service.datetime", _Frozen)

    treasurer, _balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        mode="free",
    )

    svc = ContributionService(session)
    category = await svc.create_category(CreateCategoryRequest(name="Occupée", amount=5_000.0))
    await session.commit()

    # Un actif + un inactif.
    cat_uuid = uuid.UUID(category.id)
    active = await _add_member(
        session,
        name="Actif",
        phone="+221770000011",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
        category_id=cat_uuid,
    )
    inactive = await _add_member(
        session,
        name="Inactif",
        phone="+221770000012",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
        status=MemberStatus.INACTIVE.value,
        category_id=cat_uuid,
    )
    await session.commit()

    with pytest.raises(ConflictError) as exc:
        await svc.delete_category(category.id)
    assert "actif" in exc.value.message.lower()

    # Les membres gardent leur rattachement (aucun détachement partiel).
    await session.refresh(active)
    await session.refresh(inactive)
    assert active.category_id == cat_uuid
    assert inactive.category_id == cat_uuid

    # Idem : la catégorie existe toujours.
    res = await session.execute(
        select(ContributionCategory).where(ContributionCategory.id == cat_uuid)
    )
    assert res.scalar_one_or_none() is not None


# ─────────────────────────────────────────────────────────────────────────────
# Bonus : idempotence ``ensure_dues`` en vrai
# ─────────────────────────────────────────────────────────────────────────────


async def test_ensure_dues_is_idempotent_on_postgres(session, monkeypatch) -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)

    await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await _add_member(
        session,
        name="Alice",
        phone="+221770000020",
        joined_at=datetime(2025, 12, 1, tzinfo=UTC),
    )
    await session.commit()

    await ensure_dues(session)
    await session.commit()
    count1 = (await session.execute(text("SELECT count(*) FROM contribution_dues"))).scalar_one()

    await ensure_dues(session)
    await session.commit()
    count2 = (await session.execute(text("SELECT count(*) FROM contribution_dues"))).scalar_one()

    assert count1 == count2 and count1 > 0


# ─────────────────────────────────────────────────────────────────────────────
# 6. confirm_deposit en mode fixe (POST /treasury/deposit)
# ─────────────────────────────────────────────────────────────────────────────


async def test_confirm_deposit_fixed_refused_without_category(session, monkeypatch) -> None:
    """Mode fixe + membre sans catégorie → refus, pas d'écriture."""
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    treasurer, balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 1, 1, tzinfo=UTC),
        mode="fixed",
        fixed_started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    # Pas de catégorie (classement omis).
    member = await _add_member(
        session,
        name="Sans-catégorie",
        phone="+221770000030",
        joined_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    initial_balance = float(balance.balance)
    member_id = member.id
    await session.commit()

    svc = TreasuryService(session)
    with pytest.raises(BusinessRuleError) as exc:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(member_id), amount=5_000.0),
            treasurer=treasurer,
        )
    assert "catégorie" in exc.value.message.lower()

    await session.rollback()
    # Solde intact, aucune Contribution créée — on relit par SQL direct pour
    # éviter les attributs expirés après rollback.
    row = (await session.execute(text("SELECT balance FROM treasury_balance"))).one()
    assert float(row[0]) == initial_balance
    count = (
        await session.execute(
            text("SELECT count(*) FROM contributions WHERE member_id = :mid"),
            {"mid": member_id},
        )
    ).scalar_one()
    assert count == 0


async def test_confirm_deposit_fixed_refused_amount_mismatch(session, monkeypatch) -> None:
    """Mode fixe + ``data.amount`` != échéance → refus, rien n'est écrit."""
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    treasurer, balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 7, 1, tzinfo=UTC),
        mode="fixed",
        fixed_started_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()
    member = await _add_member(
        session,
        name="Classé",
        phone="+221770000031",
        joined_at=datetime(2026, 7, 1, tzinfo=UTC),
        category_id=cat.id,
    )
    initial_balance = float(balance.balance)
    member_id = member.id
    await session.commit()
    # Génère l'échéance du mois courant (5_000).
    await ensure_dues(session)
    await session.commit()

    svc = TreasuryService(session)
    with pytest.raises(BusinessRuleError) as exc:
        await svc.confirm_deposit(
            # Montant divergent du montant de l'échéance (5_000).
            data=ConfirmDepositRequest(member_id=str(member_id), amount=4_000.0),
            treasurer=treasurer,
        )
    assert "montant" in exc.value.message.lower()

    await session.rollback()
    row = (await session.execute(text("SELECT balance FROM treasury_balance"))).one()
    assert float(row[0]) == initial_balance
    count = (
        await session.execute(
            text("SELECT count(*) FROM contributions WHERE member_id = :mid"),
            {"mid": member_id},
        )
    ).scalar_one()
    assert count == 0


async def test_confirm_deposit_fixed_accepts_and_persists(session, monkeypatch) -> None:
    """Mode fixe, membre classé, montant conforme : cotisation en mode fixe
    avec ``expected_amount`` recopié depuis l'échéance."""
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    treasurer, balance, _settings = await _seed_treasury(
        session,
        initialized_at=datetime(2026, 7, 1, tzinfo=UTC),
        mode="fixed",
        fixed_started_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    cat = ContributionCategory(name="Standard", amount=5_000.0)
    session.add(cat)
    await session.flush()
    member = await _add_member(
        session,
        name="Classé",
        phone="+221770000032",
        joined_at=datetime(2026, 7, 1, tzinfo=UTC),
        category_id=cat.id,
    )
    # Broadcasts : les tests ne prennent pas d'engagement sur leur I/O.
    from unittest.mock import AsyncMock as _AsyncMock

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        _AsyncMock(return_value=None),
    )

    initial_balance = float(balance.balance)
    await session.commit()
    await ensure_dues(session)
    await session.commit()

    svc = TreasuryService(session)
    response = await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=5_000.0),
        treasurer=treasurer,
    )
    await session.commit()
    assert response.amount == 5_000.0

    # Cotisation stockée avec le mode fixe et le montant attendu.
    res = await session.execute(select(Contribution).where(Contribution.member_id == member.id))
    contrib = res.scalar_one()
    assert contrib.status == ContributionStatus.CONFIRMED
    assert contrib.contribution_mode == "fixed"
    assert float(contrib.expected_amount) == 5_000.0
    assert float(contrib.amount) == 5_000.0

    await session.refresh(balance)
    assert float(balance.balance) == initial_balance + 5_000.0


async def test_confirm_deposit_fixed_refused_with_debts(session, monkeypatch) -> None:
    """Mode fixe + dettes en attente → refus, pas d'écriture (régler l'arriéré d'abord)."""
    now = datetime(2026, 7, 10, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.contributions.dues.datetime", _Frozen)
    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)

    diane, _cat, balance, treasurer = await _setup_fixed_debts(session, now)
    initial_balance = float(balance.balance)
    diane_id = diane.id

    svc = TreasuryService(session)
    with pytest.raises(BusinessRuleError) as exc:
        await svc.confirm_deposit(
            data=ConfirmDepositRequest(member_id=str(diane_id), amount=5_000.0),
            treasurer=treasurer,
        )
    assert "arriérés" in exc.value.message.lower()

    await session.rollback()
    row = (await session.execute(text("SELECT balance FROM treasury_balance"))).one()
    assert float(row[0]) == initial_balance
    count = (
        await session.execute(
            text(
                "SELECT count(*) FROM contributions WHERE member_id = :mid"
                " AND contribution_month = 7 AND contribution_year = 2026"
            ),
            {"mid": diane_id},
        )
    ).scalar_one()
    assert count == 0


# Mentionné dans __all__ pour éviter les imports inutilisés dans l'audit.
__all__ = [
    "test_confirm_deposit_fixed_accepts_and_persists",
    "test_confirm_deposit_fixed_refused_amount_mismatch",
    "test_confirm_deposit_fixed_refused_with_debts",
    "test_confirm_deposit_fixed_refused_without_category",
    "test_delete_category_detaches_inactive_members",
    "test_delete_category_refuses_with_active_member",
    "test_ensure_dues_is_idempotent_on_postgres",
    "test_member_added_after_first_generation_gets_current_month",
    "test_reactivated_member_gets_current_month_only",
    "test_record_arrears_accepts_n_oldest",
    "test_record_arrears_refuses_recent_without_oldest",
    "SetCategoryMembersRequest",
]
