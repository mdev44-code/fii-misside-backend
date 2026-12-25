"""Tests de l'initialisation unique de la caisse.

La caisse ne doit s'initialiser qu'UNE seule fois. Les cas couverts :

1. Première initialisation acceptée (``initialized_at`` null → OK).
2. Seconde initialisation refusée avec HTTP 409 ``ConflictError``
   et le solde en base reste strictement inchangé (pas d'audit log
   ni de transaction non plus).
3. Refus même si ``initialized_by`` est null (membre supprimé, ON
   DELETE SET NULL) : seul ``initialized_at`` fait foi.
4. Un membre simple (rôle ``member``) se voit refuser l'accès à
   ``POST /treasury/init`` (HTTP 403, ``require_treasurer``).

Les tests de service manipulent un mini-fake d'``AsyncSession`` : le
vrai SQL ``SELECT ... FOR UPDATE`` n'est pas joué, on vérifie seulement
que la requête est bien construite avec ``with_for_update()`` et que
la logique de refus se déclenche sans mutation.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.models import TreasuryBalance
from app.shared.enums import Role
from app.shared.exceptions import ConflictError

# ─────────────────────────────────────────────────────────────────────────────
# Doubles de test
# ─────────────────────────────────────────────────────────────────────────────


class _FakeTreasurer:
    """Comptable minimaliste pour alimenter ``initialize_balance``."""

    def __init__(
        self,
        *,
        member_id: uuid.UUID | None = None,
        full_name: str = "Alice Treasurer",
        role: str = Role.TREASURER.value,
    ) -> None:
        self.id = member_id or uuid.uuid4()
        self.full_name = full_name
        self.role = role


class _TrackingDB:
    """AsyncSession mocké : trace les objets ajoutés et les appels à flush().

    - ``execute(stmt)`` renvoie un résultat dont ``scalar_one_or_none()``
      retourne l'instance ``TreasuryBalance`` passée au constructeur
      (ou ``None`` pour simuler une table vide).
    - ``add`` empile dans ``self.added`` et attribue immédiatement un
      UUID aux ``TreasuryBalance`` fraîchement créés (simule l'effet
      du flush côté SQLAlchemy).
    - ``flush`` incrémente ``self.flush_count`` — utile pour vérifier
      qu'un refus n'a produit aucun flush.
    """

    def __init__(self, existing: TreasuryBalance | None = None) -> None:
        self._existing = existing
        self.added: list = []
        self.flush_count = 0
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=self._existing)
        return result

    def add(self, obj) -> None:
        self.added.append(obj)
        if isinstance(obj, TreasuryBalance) and getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def flush(self) -> None:
        self.flush_count += 1


def _initialized_balance(
    *,
    balance: float = 50_000.0,
    initialized_at: datetime | None = None,
    initialized_by: uuid.UUID | None = None,
) -> TreasuryBalance:
    """Construit une ``TreasuryBalance`` déjà initialisée pour le test."""
    row = TreasuryBalance(balance=balance, initial_balance=balance)
    row.id = uuid.uuid4()
    row.initialized_at = initialized_at or datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    row.initialized_by = initialized_by
    return row


# ─────────────────────────────────────────────────────────────────────────────
# 1 — première initialisation acceptée
# ─────────────────────────────────────────────────────────────────────────────


async def test_first_initialization_is_accepted() -> None:
    """Table vide : la caisse est créée et ``initialized_at`` est posé."""
    db = _TrackingDB(existing=None)
    svc = TreasuryService(db)
    treasurer = _FakeTreasurer()

    response = await svc.initialize_balance(
        initial_balance=120_000.0,
        treasurer=treasurer,
    )

    # Une ``TreasuryBalance`` fraîche a bien été ajoutée à la session.
    created = [o for o in db.added if isinstance(o, TreasuryBalance)]
    assert len(created) == 1
    assert float(created[0].balance) == 120_000.0
    assert created[0].initialized_at is not None
    assert created[0].initialized_by == treasurer.id

    # La requête de lecture est bien un SELECT ... FOR UPDATE.
    assert any("FOR UPDATE" in str(stmt.compile()).upper() for stmt in db.executed)

    # La réponse reflète le nouveau solde.
    assert response.balance == 120_000.0
    assert response.initial_balance == 120_000.0
    assert response.initialized_by_name == treasurer.full_name


# ─────────────────────────────────────────────────────────────────────────────
# 2 — seconde initialisation refusée (409) sans mutation
# ─────────────────────────────────────────────────────────────────────────────


async def test_second_initialization_raises_conflict_and_keeps_balance() -> None:
    """``ConflictError`` (409) ; solde, timestamps et journaux intacts."""
    existing = _initialized_balance(balance=42_000.0)
    before_balance = float(existing.balance)
    before_initial = float(existing.initial_balance)
    before_at = existing.initialized_at
    before_by = existing.initialized_by

    db = _TrackingDB(existing=existing)
    svc = TreasuryService(db)
    treasurer = _FakeTreasurer()

    with pytest.raises(ConflictError) as excinfo:
        await svc.initialize_balance(
            initial_balance=999_999.0,
            treasurer=treasurer,
        )

    # Status HTTP 409 + message lisible.
    assert excinfo.value.status_code == 409
    assert "déjà" in excinfo.value.message.lower()

    # Rien n'a été modifié sur la ligne existante.
    assert float(existing.balance) == before_balance
    assert float(existing.initial_balance) == before_initial
    assert existing.initialized_at == before_at
    assert existing.initialized_by == before_by

    # Aucune transaction ni audit log n'a été ajouté, aucun flush émis.
    assert db.added == []
    assert db.flush_count == 0


# ─────────────────────────────────────────────────────────────────────────────
# 3 — refus même si initialized_by est null
# ─────────────────────────────────────────────────────────────────────────────


async def test_refuses_even_when_initialized_by_is_null() -> None:
    """Le comptable initial a été supprimé (``ON DELETE SET NULL``) :
    ``initialized_by`` vaut None mais ``initialized_at`` est posé → refus."""
    existing = _initialized_balance(
        balance=10_000.0,
        initialized_at=datetime(2026, 3, 1, 9, 0, tzinfo=UTC),
        initialized_by=None,  # le comptable d'origine n'existe plus
    )

    db = _TrackingDB(existing=existing)
    svc = TreasuryService(db)
    treasurer = _FakeTreasurer()

    with pytest.raises(ConflictError):
        await svc.initialize_balance(initial_balance=1.0, treasurer=treasurer)

    # Solde strictement conservé.
    assert float(existing.balance) == 10_000.0
    assert existing.initialized_by is None
    assert db.added == []
    assert db.flush_count == 0


# ─────────────────────────────────────────────────────────────────────────────
# 4 — un membre simple se voit refuser l'accès (403)
# ─────────────────────────────────────────────────────────────────────────────


def test_initialize_refused_for_non_treasurer_member() -> None:
    """``require_treasurer`` refuse un rôle ``member`` : HTTP 403.

    On monte une mini-app FastAPI (pas de lifespan sur Redis) et on
    surcharge ``get_current_member`` + ``get_db`` pour éviter toute
    I/O réelle. ``require_treasurer`` dépend de ``get_current_member``
    et lèvera une ``HTTPException(403)`` pour un simple membre.
    """
    from app.dependencies import get_current_member
    from app.domains.treasury.router import router
    from app.infrastructure.database.session import get_db

    app = FastAPI()
    app.include_router(router, prefix="/treasury")

    plain_member = _FakeTreasurer(role=Role.MEMBER.value, full_name="Simple Member")
    app.dependency_overrides[get_current_member] = lambda: plain_member
    app.dependency_overrides[get_db] = lambda: MagicMock()

    client = TestClient(app)
    response = client.post("/treasury/init", json={"initial_balance": 50_000})

    assert response.status_code == 403
