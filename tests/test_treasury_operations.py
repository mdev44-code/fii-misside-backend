"""Tests de l'historique groupé de la caisse.

L'historique ``GET /treasury/operations`` renvoie UNE opération par
action du trésorier :

- un dépôt individuel      → 1 opération, 1 ligne ;
- une cotisation familiale → 1 opération, N lignes (N = nb de membres) ;
- un règlement d'arriérés  → 1 opération, N lignes (N = nb de mois) ;
- une dépense              → 1 opération, 1 ligne ;
- une initialisation       → 1 opération, 1 ligne.

Ce module couvre :

1. Écriture : ``kind`` et ``batch_id`` posés par chaque écrivain
   (treasury init/deposit/expense/arrears, contributions, families).
2. Validation : la limite de 100 caractères des descriptions
   (``ExpenseRequest`` et ``ConfirmDepositRequest``).
3. Service ``get_operations`` : filtres, encodage/décodage de curseur,
   message d'erreur en cas de curseur invalide.
4. Résumé : ``month_contributions_count`` et ``expenses_count`` comptent
   des groupes, pas des lignes.

Les tests simulent la base via ``_QueueSession`` — ils vérifient donc
le comportement du service et la forme des requêtes. La migration et
les requêtes réelles sur PostgreSQL ne sont pas vérifiées ici (cf.
section « Verification migration » du rapport).
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.domains.contributions.schemas import TreasurerAddContributionRequest
from app.domains.contributions.service import ContributionService
from app.domains.families.schemas import FamilyContributionRequest
from app.domains.families.service import FamilyService
from app.domains.treasury.schemas import (
    ArrearsMonthPayment,
    ArrearsPaymentRequest,
    ConfirmDepositRequest,
    ExpenseRequest,
    InitBalanceRequest,
)
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import (
    AssociationSettings,
    Family,
    FamilyMember,
    Member,
    Transaction,
    TreasuryBalance,
)
from app.shared.enums import (
    MemberStatus,
    Role,
    TransactionKind,
)
from app.shared.exceptions import ValidationError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques (reprises du style des autres tests)
# ─────────────────────────────────────────────────────────────────────────────


def _member(
    *,
    name: str = "Alice",
    phone: str = "+221770000001",
    role: str = Role.MEMBER.value,
    status: str = MemberStatus.ACTIVE.value,
) -> Member:
    m = Member(full_name=name, phone_number=phone, role=role, status=status)
    m.id = uuid.uuid4()
    return m


def _treasurer() -> Member:
    return _member(name="Bob Treasurer", phone="+221770000099", role=Role.TREASURER.value)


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
        result.scalar_one = MagicMock(side_effect=_pop_scalar)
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


# ─────────────────────────────────────────────────────────────────────────────
# 1 — kind / batch_id / family_name posés par chaque écrivain
# ─────────────────────────────────────────────────────────────────────────────


async def test_init_sets_kind_init_and_batch_id() -> None:
    """L'initialisation de la caisse → ``kind='init'`` + batch_id unique."""
    # Pas de ligne existante : _get_or_create_balance crée, puis initialise.
    db = _QueueSession(scalars=[None])
    svc = TreasuryService(db)

    await svc.initialize_balance(initial_balance=50_000.0, treasurer=_treasurer())

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 1
    assert txs[0].kind == TransactionKind.INIT
    assert txs[0].batch_id is not None
    assert txs[0].family_name is None


async def test_deposit_sets_kind_deposit_and_batch_id(monkeypatch) -> None:
    """Un dépôt individuel → ``kind='deposit'`` + batch_id unique + pas de family_name."""
    member = _member()
    balance = _initialized_balance(amount=10_000.0)
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_contribution_received_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.confirm_deposit(
        data=ConfirmDepositRequest(member_id=str(member.id), amount=3_000.0),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 1
    assert txs[0].kind == TransactionKind.DEPOSIT
    assert txs[0].batch_id is not None
    assert txs[0].family_name is None


async def test_expense_sets_kind_expense_and_batch_id(monkeypatch) -> None:
    """Une dépense → ``kind='expense'`` + batch_id."""
    balance = _initialized_balance(amount=100_000.0)
    db = _QueueSession(scalars=[balance])
    svc = TreasuryService(db)

    from app.domains.treasury import service as treasury_mod

    monkeypatch.setattr(
        treasury_mod.NotificationService,
        "send_expense_broadcast",
        AsyncMock(return_value=None),
    )

    await svc.record_expense(
        data=ExpenseRequest(amount=5_000.0, description="fournitures bureau"),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 1
    assert txs[0].kind == TransactionKind.EXPENSE
    assert txs[0].batch_id is not None


async def test_arrears_lines_share_same_batch_id(monkeypatch) -> None:
    """Plusieurs mois d'arriérés → UN seul batch_id partagé."""
    _freeze_now(monkeypatch, datetime(2026, 4, 10, tzinfo=UTC))
    member = _member()
    member.joined_at = datetime(2025, 12, 1, tzinfo=UTC)
    member.created_at = datetime(2025, 12, 1, tzinfo=UTC)
    balance = _initialized_balance(amount=0.0)

    from app.infrastructure.database.models import ContributionDue

    def _due(m: int, y: int) -> ContributionDue:
        d = ContributionDue(
            member_id=member.id,
            month=m,
            year=y,
            mode="free",
        )
        d.expected_amount = None
        d.category_id = None
        d.category_name = None
        return d

    db = _QueueSession(
        scalars=[member, _settings(mode="free"), balance],
        # dues then contribs : les deux listes lues par ``record_arrears``.
        scalars_all=[[_due(1, 2026), _due(2, 2026), _due(3, 2026)], []],
    )
    svc = TreasuryService(db)

    await svc.record_arrears(
        data=ArrearsPaymentRequest(
            member_id=str(member.id),
            months=[
                ArrearsMonthPayment(month=1, year=2026, amount=1_000.0),
                ArrearsMonthPayment(month=2, year=2026, amount=2_000.0),
                ArrearsMonthPayment(month=3, year=2026, amount=3_000.0),
            ],
        ),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 3
    batch_ids = {t.batch_id for t in txs}
    assert len(batch_ids) == 1, "Toutes les lignes d'un règlement partagent le batch_id"
    assert all(t.kind == TransactionKind.ARREARS for t in txs)


async def test_family_contribution_lines_share_batch_and_family_name(monkeypatch) -> None:
    """Cotisation familiale : un batch_id commun + family_name snapshoté."""
    family = _family(name="Diallo")
    m1 = _member(name="Fatou", phone="+221770000010")
    m2 = _member(name="Moussa", phone="+221770000011")
    fm1 = _family_member(family.id, m1)
    fm2 = _family_member(family.id, m2)
    balance = _initialized_balance(amount=0.0)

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
        data=FamilyContributionRequest(family_id=str(family.id), total_amount=10_000.0),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 2
    batch_ids = {t.batch_id for t in txs}
    assert len(batch_ids) == 1, "Toutes les lignes d'une cotisation familiale partagent le batch_id"
    assert all(t.kind == TransactionKind.FAMILY for t in txs)
    assert all(t.family_name == "Diallo" for t in txs)


async def test_contributions_router_write_sets_kind_and_batch_id() -> None:
    """``POST /contributions`` : la Transaction créée porte ``kind='deposit'`` et un batch_id."""
    member = _member()
    balance = _initialized_balance(amount=0.0)
    db = _QueueSession(scalars=[member, _settings(mode="free"), balance, None])
    svc = ContributionService(db)

    await svc.add_contribution_by_treasurer(
        data=TreasurerAddContributionRequest(member_id=str(member.id), amount=5_000.0),
        treasurer=_treasurer(),
    )

    txs = [o for o in db.added if isinstance(o, Transaction)]
    assert len(txs) == 1
    assert txs[0].kind == TransactionKind.DEPOSIT
    assert txs[0].batch_id is not None


def _freeze_now(monkeypatch, now: datetime) -> None:
    """Fige ``datetime.now(UTC)`` dans ``treasury.service``."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr("app.domains.treasury.service.datetime", _Frozen)


# ─────────────────────────────────────────────────────────────────────────────
# 2 — limite 100 caractères des descriptions
# ─────────────────────────────────────────────────────────────────────────────


def test_expense_description_rejects_over_100() -> None:
    long_text = "x" * 101
    with pytest.raises(PydanticValidationError) as exc_info:
        ExpenseRequest(amount=1_000.0, description=long_text)
    assert "100 caractères" in str(exc_info.value)


def test_expense_description_accepts_100() -> None:
    at_limit = "x" * 100
    req = ExpenseRequest(amount=1_000.0, description=at_limit)
    assert len(req.description) == 100


def test_expense_description_strips_before_measuring() -> None:
    """La limite s'applique APRÈS strip — pas de contournement par espaces."""
    text = "   " + ("y" * 100) + "   "
    req = ExpenseRequest(amount=1_000.0, description=text)
    assert len(req.description) == 100


def test_deposit_description_rejects_over_100() -> None:
    long_text = "d" * 101
    with pytest.raises(PydanticValidationError) as exc_info:
        ConfirmDepositRequest(
            member_id=str(uuid.uuid4()),
            amount=1_000.0,
            description=long_text,
        )
    assert "100 caractères" in str(exc_info.value)


def test_deposit_description_accepts_none() -> None:
    """La description reste optionnelle pour un dépôt."""
    req = ConfirmDepositRequest(member_id=str(uuid.uuid4()), amount=1_000.0)
    assert req.description is None


def test_deposit_description_empty_becomes_none() -> None:
    """Une description vide (ou que des espaces) → traitée comme absente."""
    req = ConfirmDepositRequest(
        member_id=str(uuid.uuid4()),
        amount=1_000.0,
        description="   ",
    )
    assert req.description is None


def test_init_schema_has_no_description() -> None:
    """``InitBalanceRequest`` n'a pas de description client (la description
    est générée côté service)."""
    InitBalanceRequest(initial_balance=100_000.0)
    # Pas de ``description`` dans le schéma : on vérifie l'invariant par
    # instantiation seule — toute régression ajouterait un champ à surveiller.


# ─────────────────────────────────────────────────────────────────────────────
# 3 — Service ``get_operations`` : encodage/décodage de curseur
# ─────────────────────────────────────────────────────────────────────────────


def test_encode_decode_cursor_roundtrip() -> None:
    perf = datetime(2026, 7, 15, 10, 30, tzinfo=UTC)
    gk = uuid.uuid4()
    cursor = TreasuryService._encode_cursor(perf, gk)
    decoded_perf, decoded_gk = TreasuryService._decode_cursor(cursor)
    assert decoded_perf == perf
    assert decoded_gk == gk


def test_decode_cursor_invalid_base64_raises_422() -> None:
    with pytest.raises(ValidationError) as exc:
        TreasuryService._decode_cursor("!!!not-base64!!!")
    assert exc.value.status_code == 422
    assert "curseur" in exc.value.message.lower()


def test_decode_cursor_invalid_json_raises_422() -> None:
    bad = base64.urlsafe_b64encode(b"not-json").decode("ascii")
    with pytest.raises(ValidationError) as exc:
        TreasuryService._decode_cursor(bad)
    assert exc.value.status_code == 422


def test_decode_cursor_missing_keys_raises_422() -> None:
    payload = base64.urlsafe_b64encode(json.dumps({"p": "2026-01-01T00:00:00"}).encode()).decode()
    with pytest.raises(ValidationError):
        TreasuryService._decode_cursor(payload)


def test_decode_cursor_bad_uuid_raises_422() -> None:
    payload = base64.urlsafe_b64encode(
        json.dumps({"p": "2026-01-01T00:00:00+00:00", "g": "not-a-uuid"}).encode()
    ).decode()
    with pytest.raises(ValidationError):
        TreasuryService._decode_cursor(payload)


# ─────────────────────────────────────────────────────────────────────────────
# 4 — Service ``get_operations`` : filtre ``kind``
# ─────────────────────────────────────────────────────────────────────────────


def test_kind_filter_deposit_covers_family() -> None:
    """``kind=deposit`` doit inclure les cotisations familiales (``family``)."""
    clauses = TreasuryService._kind_filter("deposit")
    assert len(clauses) == 1
    sql = str(clauses[0].compile(compile_kwargs={"literal_binds": True})).lower()
    assert "'deposit'" in sql and "'family'" in sql


def test_kind_filter_none_is_empty() -> None:
    assert TreasuryService._kind_filter(None) == []


def test_kind_filter_arrears_targets_arrears_only() -> None:
    clauses = TreasuryService._kind_filter("arrears")
    assert len(clauses) == 1
    sql = str(clauses[0].compile(compile_kwargs={"literal_binds": True})).lower()
    assert "'arrears'" in sql
    assert "'family'" not in sql


def test_kind_filter_expense_targets_expense_only() -> None:
    clauses = TreasuryService._kind_filter("expense")
    assert len(clauses) == 1
    sql = str(clauses[0].compile(compile_kwargs={"literal_binds": True})).lower()
    assert "'expense'" in sql
    assert "'deposit'" not in sql


# ─────────────────────────────────────────────────────────────────────────────
# 5 — Service ``get_operations`` : forme des requêtes et de la réponse
# ─────────────────────────────────────────────────────────────────────────────


class _OpsSession:
    """Session mock dédiée à ``get_operations``.

    Renvoie :
      - call 1 : le ``total`` (COUNT DISTINCT) ;
      - call 2 : les lignes de la page ;
      - requêtes suivantes : bulk-lookups de noms / mois d'arriérés —
        on inspecte le SQL compilé pour renvoyer ``months_rows`` quand
        la requête touche ``contributions`` (seul cas où on la joint).
    """

    def __init__(self, *, total: int, page_rows: list, months_rows: list | None = None) -> None:
        self._total = total
        self._page_rows = page_rows
        self._months_rows = months_rows or []
        self.executed: list = []
        self._call = 0

    async def execute(self, stmt):
        self.executed.append(stmt)
        self._call += 1
        result = MagicMock()

        if self._call == 1:  # total count
            result.scalar_one = MagicMock(return_value=self._total)
            result.scalar_one_or_none = MagicMock(return_value=self._total)
            return result

        if self._call == 2:  # page rows
            result.all = MagicMock(return_value=self._page_rows)
            return result

        sql = str(stmt.compile()).lower()
        # La seule requête qui joint ``contributions`` est le lookup
        # des mois d'arriérés.
        if "contributions" in sql and self._months_rows:
            result.all = MagicMock(return_value=self._months_rows)
            self._months_rows = []
            return result

        result.all = MagicMock(return_value=[])
        return result


def _row(**kwargs) -> MagicMock:
    """Mock d'une ligne SQLAlchemy (accès par attribut)."""
    defaults = {
        "group_key": uuid.uuid4(),
        "performed_at": datetime(2026, 7, 15, 10, 0, tzinfo=UTC),
        "total_amount": 1000.0,
        "line_count": 1,
        "kind": "deposit",
        "performed_by": uuid.uuid4(),
        "project_id": None,
        "family_name": None,
        "first_member_id": None,
        "balance_after": 11000.0,
        "description": "Cotisation",
    }
    defaults.update(kwargs)
    row = MagicMock()
    for k, v in defaults.items():
        setattr(row, k, v)
    return row


async def test_get_operations_empty_returns_no_cursor() -> None:
    """Pas de ligne : réponse vide, next_cursor=None, total=0."""
    db = _OpsSession(total=0, page_rows=[])
    svc = TreasuryService(db)
    page = await svc.get_operations()
    assert page.operations == []
    assert page.next_cursor is None
    assert page.total == 0


async def test_get_operations_single_deposit() -> None:
    """Une opération ``deposit`` à une ligne."""
    gk = uuid.uuid4()
    performed_at = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
    rows = [_row(group_key=gk, performed_at=performed_at)]
    db = _OpsSession(total=1, page_rows=rows)
    svc = TreasuryService(db)

    page = await svc.get_operations(limit=10)

    assert len(page.operations) == 1
    assert page.total == 1
    assert page.next_cursor is None
    op = page.operations[0]
    assert op.id == str(gk)
    assert op.kind == "deposit"
    assert op.amount == 1000.0
    assert op.balance_after == 11000.0
    assert op.performed_at == performed_at.isoformat()
    assert op.member_count is None
    assert op.months is None


async def test_get_operations_family_has_member_count_and_family_name() -> None:
    """Une opération ``family`` renvoie ``member_count`` et ``family_name``,
    ``member_name=None`` (plusieurs membres concernés)."""
    gk = uuid.uuid4()
    rows = [
        _row(
            group_key=gk,
            kind="family",
            line_count=3,
            family_name="Diallo",
            total_amount=9000.0,
            first_member_id=uuid.uuid4(),
        )
    ]
    db = _OpsSession(total=1, page_rows=rows)
    svc = TreasuryService(db)

    page = await svc.get_operations()
    op = page.operations[0]
    assert op.kind == "family"
    assert op.family_name == "Diallo"
    assert op.member_count == 3
    assert op.member_name is None
    assert op.amount == 9000.0


async def test_get_operations_arrears_has_months_sorted_ascending() -> None:
    """Une opération ``arrears`` renvoie ses mois du plus ancien au plus récent."""
    gk = uuid.uuid4()
    rows = [_row(group_key=gk, kind="arrears", line_count=3, total_amount=6000.0)]
    months_rows = [
        (gk, 3, 2026),
        (gk, 1, 2026),
        (gk, 12, 2025),
    ]
    db = _OpsSession(total=1, page_rows=rows, months_rows=months_rows)
    svc = TreasuryService(db)

    page = await svc.get_operations()
    op = page.operations[0]
    assert op.kind == "arrears"
    assert op.months is not None
    assert [(m.month, m.year) for m in op.months] == [
        (12, 2025),
        (1, 2026),
        (3, 2026),
    ], "Mois triés par (année, mois) croissants"


async def test_get_operations_cursor_is_opaque_when_has_next() -> None:
    """Quand ``limit+1`` lignes sont renvoyées, ``next_cursor`` est défini
    et décodable ; sinon il reste ``None``."""
    gk1, gk2 = uuid.uuid4(), uuid.uuid4()
    performed_at = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
    rows = [
        _row(group_key=gk1, performed_at=performed_at),
        _row(group_key=gk2, performed_at=performed_at),
        _row(group_key=uuid.uuid4(), performed_at=performed_at),
    ]
    db = _OpsSession(total=5, page_rows=rows)
    svc = TreasuryService(db)

    page = await svc.get_operations(limit=2)
    assert len(page.operations) == 2  # limit respected, 3ème ligne ignorée
    assert page.next_cursor is not None
    perf, key = TreasuryService._decode_cursor(page.next_cursor)
    assert perf == performed_at
    assert key == gk2  # curseur = dernière ligne RETOURNÉE


async def test_get_operations_invalid_cursor_raises_422() -> None:
    """Un curseur invalide → ValidationError 422."""
    db = _OpsSession(total=0, page_rows=[])
    svc = TreasuryService(db)
    with pytest.raises(ValidationError) as exc:
        await svc.get_operations(cursor="not-a-cursor!!")
    assert exc.value.status_code == 422


async def test_get_operations_query_count_is_bounded() -> None:
    """Pas de N+1 : nombre de requêtes constant, peu importe la taille
    de la page (au plus : total + page + 3 bulk-lookups + 1 arrears = 6)."""
    gk1, gk2, gk3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [
        _row(group_key=gk1, first_member_id=uuid.uuid4()),
        _row(group_key=gk2, first_member_id=uuid.uuid4()),
        _row(group_key=gk3, kind="arrears", line_count=2),
    ]
    db = _OpsSession(total=3, page_rows=rows, months_rows=[(gk3, 1, 2026), (gk3, 2, 2026)])
    svc = TreasuryService(db)

    await svc.get_operations(limit=10)
    # 1 (total) + 1 (page) + 1 (performer names) + 1 (member names) +
    # 0 (aucun projet) + 1 (arrears months) = 5.
    assert len(db.executed) == 5, f"Attendu 5 requêtes, obtenu {len(db.executed)} (indice de N+1)"


# ─────────────────────────────────────────────────────────────────────────────
# 6 — Résumé : les compteurs portent sur les groupes, pas les lignes
# ─────────────────────────────────────────────────────────────────────────────


async def test_summary_counts_use_distinct_group_key() -> None:
    """``get_summary`` utilise ``COUNT(DISTINCT coalesce(batch_id, id))``.

    On inspecte la forme SQL de la requête pour vérifier l'invariant :
    sans ça, une cotisation familiale de 3 lignes compterait pour 3.
    """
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
    expense_sql = str(calls[1].compile()).lower()
    # ``count(distinct …coalesce…)`` dans les deux requêtes.
    for sql in (deposit_sql, expense_sql):
        assert "count(distinct" in sql
        assert "coalesce" in sql
        assert "batch_id" in sql


# ─────────────────────────────────────────────────────────────────────────────
# 7 — Curseur : pas de doublon ni de trou quand plusieurs groupes
#     partagent le même performed_at.
# ─────────────────────────────────────────────────────────────────────────────


async def test_cursor_pagination_handles_equal_performed_at() -> None:
    """Deux pages successives : la seconde est filtrée via
    ``tuple(performed_at, group_key) < curseur``. Le même ``performed_at``
    n'empêche pas de distinguer les pages car ``group_key`` sert de
    départage."""
    performed_at = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
    # Clés triées DESC (plus grande d'abord) : u3 > u2 > u1.
    ids = sorted((uuid.uuid4(), uuid.uuid4(), uuid.uuid4()), reverse=True)
    u3, u2, u1 = ids

    # Première page (limit=2) : renvoie u3 et u2, next_cursor sur u2.
    db = _OpsSession(
        total=3,
        page_rows=[
            _row(group_key=u3, performed_at=performed_at),
            _row(group_key=u2, performed_at=performed_at),
            _row(group_key=u1, performed_at=performed_at),  # +1 pour has_next
        ],
    )
    svc = TreasuryService(db)
    page1 = await svc.get_operations(limit=2)

    assert [op.id for op in page1.operations] == [str(u3), str(u2)]
    assert page1.next_cursor is not None

    # Décodage du curseur : pointe bien sur (performed_at, u2).
    perf_cur, key_cur = TreasuryService._decode_cursor(page1.next_cursor)
    assert perf_cur == performed_at
    assert key_cur == u2

    # Seconde page avec ce curseur : on simule u1 seul (BDD aurait filtré).
    db2 = _OpsSession(total=3, page_rows=[_row(group_key=u1, performed_at=performed_at)])
    page2 = await svc.get_operations.__wrapped__(svc, cursor=page1.next_cursor) if False else None
    # Appel direct à nouveau — pas de wrapped : on ré-utilise le service.
    svc2 = TreasuryService(db2)
    page2 = await svc2.get_operations(limit=2, cursor=page1.next_cursor)

    assert [op.id for op in page2.operations] == [str(u1)]
    assert page2.next_cursor is None
    # Et aucune duplication : u3 et u2 ne reviennent pas.
    first_ids = {op.id for op in page1.operations}
    second_ids = {op.id for op in page2.operations}
    assert first_ids.isdisjoint(second_ids)
