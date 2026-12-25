"""Tests du résumé de caisse (``GET /treasury/summary``).

Couvre :

1. Fenêtre du mois courant — `_current_month_window` :
   mois « ordinaire », janvier, décembre → janvier (bascule d'année).
2. Mois vide → zéros (COALESCE(SUM, 0) côté SQL).
3. Dépôts du mois en cours + dépôts du mois précédent : seuls ceux
   du mois courant sont additionnés (vérifié via les bornes injectées
   dans le WHERE du SELECT agrégé).
4. Deux dépôts du même membre s'additionnent (SUM côté SQL).
5. Passage décembre → janvier : la borne haute est bien le 1er janvier
   de l'année suivante.
6. Accès sans authentification refusé (HTTPBearer, auto_error=True).

La BDD est mockée : on capture les `execute(stmt)` du service et on
inspecte les paramètres liés (`compiled.params`) pour vérifier que le
service utilise bien les bonnes bornes temporelles.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domains.treasury.service import TreasuryService
from app.shared.enums import TransactionStatus, TransactionType

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _mock_db_returning(deposit_aggregate, expense_aggregate):
    """Construit un AsyncSession mocké qui renvoie, dans l'ordre :
    (sum, count) pour les dépôts puis (sum, count) pour les dépenses.
    """
    calls: list = []

    async def execute(stmt):
        calls.append(stmt)
        result = MagicMock()
        if len(calls) == 1:
            result.one = MagicMock(return_value=deposit_aggregate)
        else:
            result.one = MagicMock(return_value=expense_aggregate)
        return result

    db = MagicMock()
    db.execute = execute
    return db, calls


def _bind_params(stmt) -> dict:
    """Retourne les paramètres liés de la requête compilée."""
    return dict(stmt.compile().params)


def _datetime_bounds(stmt) -> list[datetime]:
    """Extrait les valeurs de type `datetime` des bind params du statement
    — ce sont les bornes du mois courant dans le WHERE."""
    return sorted(v for v in _bind_params(stmt).values() if isinstance(v, datetime))


# ─────────────────────────────────────────────────────────────────────────────
# 1 — fenêtre du mois courant
# ─────────────────────────────────────────────────────────────────────────────


def test_month_window_regular_month() -> None:
    now = datetime(2026, 6, 15, 10, 30, tzinfo=UTC)
    start, end = TreasuryService._current_month_window(now)
    assert start == datetime(2026, 6, 1, tzinfo=UTC)
    assert end == datetime(2026, 7, 1, tzinfo=UTC)


def test_month_window_january() -> None:
    now = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    start, end = TreasuryService._current_month_window(now)
    assert start == datetime(2027, 1, 1, tzinfo=UTC)
    assert end == datetime(2027, 2, 1, tzinfo=UTC)


def test_month_window_december_rolls_over_year() -> None:
    """Décembre : la borne haute doit être le 1er janvier de l'année suivante."""
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    start, end = TreasuryService._current_month_window(now)
    assert start == datetime(2026, 12, 1, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, tzinfo=UTC)


# ─────────────────────────────────────────────────────────────────────────────
# 2 — mois vide → zéros
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_summary_empty_month_returns_zeros() -> None:
    """Aucun dépôt ni dépense : tous les agrégats à 0 (COALESCE côté SQL)."""
    db, _ = _mock_db_returning(deposit_aggregate=(0, 0), expense_aggregate=(0, 0))
    svc = TreasuryService(db)

    summary = await svc.get_summary()

    assert summary.month_contributions == 0.0
    assert summary.month_contributions_count == 0
    assert summary.total_expenses == 0.0
    assert summary.expenses_count == 0
    # month/year reflètent le mois courant UTC — on vérifie juste leur type.
    assert isinstance(summary.month, int) and 1 <= summary.month <= 12
    assert isinstance(summary.year, int) and summary.year >= 2026


# ─────────────────────────────────────────────────────────────────────────────
# 3 — dépôts du mois courant uniquement (bornes de WHERE correctes)
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_summary_only_counts_current_month_deposits(monkeypatch) -> None:
    """La requête des dépôts filtre sur [1er du mois, 1er du mois suivant[.
    Les dépôts du mois précédent, hors de cette fenêtre, sont donc exclus
    côté SQL par les bornes injectées dans le WHERE.
    """

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401
            return datetime(2026, 7, 15, 10, 0, tzinfo=tz or UTC)

    monkeypatch.setattr("app.domains.treasury.service.datetime", _FrozenDatetime)

    db, calls = _mock_db_returning(
        deposit_aggregate=(5000.0, 1),  # seuls ceux de ce mois
        expense_aggregate=(0, 0),
    )
    svc = TreasuryService(db)

    summary = await svc.get_summary()

    assert summary.month_contributions == 5000.0
    assert summary.month_contributions_count == 1

    # La première requête (dépôts) contient bien les bornes temporelles
    # du mois courant — la seconde (dépenses) n'en contient pas.
    deposit_stmt = calls[0]
    bounds = _datetime_bounds(deposit_stmt)
    assert bounds == [
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 8, 1, tzinfo=UTC),
    ], "Un dépôt daté du 30 juin (mois précédent) tombe avant la borne basse"
    # La requête des dépenses n'a aucune borne de date.
    expense_stmt = calls[1]
    assert _datetime_bounds(expense_stmt) == []


# ─────────────────────────────────────────────────────────────────────────────
# 4 — deux dépôts du même membre s'additionnent (plomberie SQL SUM)
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_summary_sums_multiple_deposits_same_member() -> None:
    """Le service relaie fidèlement le SUM de la BDD (les deux dépôts du
    même membre sont agrégés par le SQL SUM, pas par Python)."""
    db, _ = _mock_db_returning(
        deposit_aggregate=(20000.0, 2),  # deux dépôts → somme 20000
        expense_aggregate=(15000.0, 3),
    )
    svc = TreasuryService(db)

    summary = await svc.get_summary()

    assert summary.month_contributions == 20000.0
    assert summary.month_contributions_count == 2
    assert summary.total_expenses == 15000.0
    assert summary.expenses_count == 3


# ─────────────────────────────────────────────────────────────────────────────
# 5 — passage décembre → janvier
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_summary_december_to_january_boundary(monkeypatch) -> None:
    """En décembre, la borne haute du WHERE doit être le 1er janvier
    de l'année suivante (pas le 1er janvier de l'année courante)."""

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401
            return datetime(2026, 12, 25, 10, 0, tzinfo=tz or UTC)

    # Fige le `datetime.now(UTC)` utilisé dans service.get_summary.
    monkeypatch.setattr("app.domains.treasury.service.datetime", _FrozenDatetime)

    db, calls = _mock_db_returning(
        deposit_aggregate=(3000.0, 1),
        expense_aggregate=(0, 0),
    )
    svc = TreasuryService(db)

    summary = await svc.get_summary()

    assert summary.month == 12
    assert summary.year == 2026

    deposit_stmt = calls[0]
    bounds = _datetime_bounds(deposit_stmt)
    assert bounds == [
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    ], "La borne haute doit basculer sur l'année suivante"


# ─────────────────────────────────────────────────────────────────────────────
# 6 — vérifie que la requête filtre bien sur deposit/confirmed et expense/confirmed
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_summary_filters_on_type_and_status() -> None:
    """Les deux requêtes doivent inclure les filtres métier :
    - dépôts : type=deposit ET status=confirmed
    - dépenses : type=expense ET status=confirmed
    """
    db, calls = _mock_db_returning(deposit_aggregate=(0, 0), expense_aggregate=(0, 0))
    svc = TreasuryService(db)
    await svc.get_summary()

    deposit_params = set(_bind_params(calls[0]).values())
    expense_params = set(_bind_params(calls[1]).values())

    assert TransactionType.DEPOSIT.value in deposit_params
    assert TransactionStatus.CONFIRMED.value in deposit_params
    assert TransactionType.EXPENSE.value in expense_params
    assert TransactionStatus.CONFIRMED.value in expense_params


# ─────────────────────────────────────────────────────────────────────────────
# 7 — accès sans authentification refusé
# ─────────────────────────────────────────────────────────────────────────────


def test_summary_requires_authentication() -> None:
    """Sans Authorization header, HTTPBearer(auto_error=True) refuse l'accès.

    On monte une mini-app FastAPI pour éviter le lifespan du vrai `app.main`
    (qui ping Redis au démarrage).
    """
    from app.domains.treasury.router import router

    app = FastAPI()
    app.include_router(router, prefix="/treasury")

    client = TestClient(app)
    response = client.get("/treasury/summary")

    assert response.status_code in (401, 403)
    assert response.status_code != 200
