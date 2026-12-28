"""Tests du détail d'une opération — ``GET /treasury/operations/{operation_id}``.

Une opération = une action du trésorier, regroupée par ``coalesce(batch_id, id)``.
Le détail renvoie :

- tous les champs d'une opération de la liste ;
- ``reference`` : 8 premiers caractères de l'id, en majuscules ;
- ``balance_before`` : solde avant l'opération (``null`` pour init) ;
- ``note`` : description saisie manuellement (complète pour une dépense,
  uniquement si saisie par le trésorier pour un dépôt, sinon null) ;
- ``lines`` : une ligne par membre pour une famille, une par mois pour un
  règlement d'arriérés, une seule pour un dépôt individuel, vide pour une
  dépense ou un init.

Les tests simulent la base via un ``_OpSession`` qui inspecte la forme SQL
compilée pour servir le résultat attendu (lignes, nom du trésorier, titre de
projet, noms de membres). La vérification sur PostgreSQL local est documentée
dans le résumé final.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from app.domains.treasury.service import TreasuryService
from app.shared.exceptions import NotFoundError, ValidationError

# ─────────────────────────────────────────────────────────────────────────────
# Fabriques
# ─────────────────────────────────────────────────────────────────────────────


def _row(**kwargs) -> MagicMock:
    """Mock d'une ligne SQLAlchemy du SELECT détail (accès par attribut)."""
    defaults = {
        "tx_id": uuid.uuid4(),
        "kind": "deposit",
        "amount": 1_000.0,
        "balance_after": 11_000.0,
        "performed_at": datetime(2026, 7, 15, 10, 0, tzinfo=UTC),
        "performed_by": uuid.uuid4(),
        "member_id": None,
        "project_id": None,
        "family_name": None,
        "description": None,
        "contribution_month": None,
        "contribution_year": None,
    }
    defaults.update(kwargs)
    row = MagicMock()
    for k, v in defaults.items():
        setattr(row, k, v)
    return row


class _OpSession:
    """Session mock pour ``get_operation``.

    Dispatche les résultats selon la forme SQL compilée :
      - jointure ``LEFT OUTER JOIN contributions`` → les lignes du groupe ;
      - ``FROM projects``                          → titre du projet ;
      - ``members.id IN``                          → noms de membres (bulk) ;
      - sinon (``members.id =``)                   → nom du trésorier.
    """

    def __init__(
        self,
        *,
        rows: list,
        performer_name: str | None = None,
        project_title: str | None = None,
        members: dict | None = None,
    ) -> None:
        self.rows = rows
        self.performer_name = performer_name
        self.project_title = project_title
        self.members = members or {}
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True})).lower()
        result = MagicMock()

        if "left outer join contributions" in sql:
            result.all = MagicMock(return_value=self.rows)
            return result

        if "from projects" in sql:
            result.scalar_one_or_none = MagicMock(return_value=self.project_title)
            return result

        if "members.id in" in sql:
            rows = [(mid, name) for mid, name in self.members.items()]
            result.all = MagicMock(return_value=rows)
            return result

        result.scalar_one_or_none = MagicMock(return_value=self.performer_name)
        return result


# ─────────────────────────────────────────────────────────────────────────────
# 1 — Validation de l'identifiant
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_malformed_id_raises_422() -> None:
    """Un ``operation_id`` non UUID → ValidationError 422 (message FR)."""
    db = _OpSession(rows=[])
    svc = TreasuryService(db)

    with pytest.raises(ValidationError) as exc:
        await svc.get_operation("pas-un-uuid")

    assert exc.value.status_code == 422
    assert "identifiant" in exc.value.message.lower()


async def test_get_operation_unknown_raises_404() -> None:
    """Un UUID valide mais sans ligne associée → NotFoundError 404 (FR)."""
    db = _OpSession(rows=[])
    svc = TreasuryService(db)

    missing = uuid.uuid4()
    with pytest.raises(NotFoundError) as exc:
        await svc.get_operation(str(missing))

    assert exc.value.status_code == 404
    assert "introuvable" in exc.value.message.lower()


# ─────────────────────────────────────────────────────────────────────────────
# 2 — Dépôt individuel : une ligne, balance_before cohérent
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_deposit_single_line_and_balance_before() -> None:
    gk = uuid.uuid4()
    member_id = uuid.uuid4()
    performer_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="deposit",
            amount=3_000.0,
            balance_after=13_000.0,
            performed_by=performer_id,
            member_id=member_id,
            description="Merci pour ton soutien",  # saisie trésorier
            contribution_month=7,
            contribution_year=2026,
        )
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob Treasurer",
        members={member_id: "Alice"},
    )
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.id == str(gk)
    assert detail.kind == "deposit"
    assert detail.amount == 3_000.0
    assert detail.balance_after == 13_000.0
    # dépôt : balance_before = balance_after - montant du groupe
    assert detail.balance_before == 10_000.0
    assert detail.member_name == "Alice"
    assert detail.family_name is None
    assert detail.member_count is None
    assert detail.months is None
    assert detail.performed_by_name == "Bob Treasurer"
    # ligne unique conforme à la contribution liée
    assert len(detail.lines) == 1
    line = detail.lines[0]
    assert line.member_name == "Alice"
    assert line.amount == 3_000.0
    assert line.month == 7
    assert line.year == 2026
    # saisie par le trésorier → note = description
    assert detail.note == "Merci pour ton soutien"


# ─────────────────────────────────────────────────────────────────────────────
# 3 — Cotisation familiale : une ligne par membre, triées par nom
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_family_lines_sorted_by_name() -> None:
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    m_moussa = uuid.uuid4()
    m_awa = uuid.uuid4()
    m_fatou = uuid.uuid4()
    # Ordre d'insertion mélangé ; on veut vérifier le tri par nom à la sortie.
    rows = [
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=3_000.0,
            balance_after=13_000.0,  # ordre d'écriture arbitraire
            performed_by=performer_id,
            member_id=m_moussa,
            family_name="Diallo",
            description="Cotisation familiale — Diallo — Moussa — 07/2026",
            contribution_month=7,
            contribution_year=2026,
        ),
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=3_000.0,
            balance_after=10_000.0,
            performed_by=performer_id,
            member_id=m_awa,
            family_name="Diallo",
            description="Cotisation familiale — Diallo — Awa — 07/2026",
            contribution_month=7,
            contribution_year=2026,
        ),
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=3_000.0,
            balance_after=16_000.0,  # max → balance_after du groupe
            performed_by=performer_id,
            member_id=m_fatou,
            family_name="Diallo",
            description="Cotisation familiale — Diallo — Fatou — 07/2026",
            contribution_month=7,
            contribution_year=2026,
        ),
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob Treasurer",
        members={m_moussa: "Moussa", m_awa: "Awa", m_fatou: "Fatou"},
    )
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.kind == "family"
    assert detail.family_name == "Diallo"
    assert detail.member_count == 3
    # ``member_name`` global = null pour une famille (plusieurs membres).
    assert detail.member_name is None
    assert detail.amount == 9_000.0  # somme des 3 lignes
    assert detail.balance_after == 16_000.0
    # famille : balance_before = balance_after - somme.
    assert detail.balance_before == 7_000.0
    # Tri par nom croissant.
    assert [L.member_name for L in detail.lines] == ["Awa", "Fatou", "Moussa"]
    # Chaque ligne reprend bien le mois/année de la contribution liée.
    assert all(L.month == 7 and L.year == 2026 for L in detail.lines)
    # Description auto-générée pour une famille → note null.
    assert detail.note is None


# ─────────────────────────────────────────────────────────────────────────────
# 4 — Arriérés : une ligne par mois, du plus ancien au plus récent
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_arrears_lines_sorted_oldest_to_newest() -> None:
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    member_id = uuid.uuid4()
    # Lignes d'écriture dans un ordre quelconque.
    rows = [
        _row(
            tx_id=uuid.uuid4(),
            kind="arrears",
            amount=2_000.0,
            balance_after=14_000.0,
            performed_by=performer_id,
            member_id=member_id,
            description="Arriéré Alice — 02/2026",
            contribution_month=2,
            contribution_year=2026,
        ),
        _row(
            tx_id=uuid.uuid4(),
            kind="arrears",
            amount=3_000.0,
            balance_after=17_000.0,
            performed_by=performer_id,
            member_id=member_id,
            description="Arriéré Alice — 03/2026",
            contribution_month=3,
            contribution_year=2026,
        ),
        _row(
            tx_id=uuid.uuid4(),
            kind="arrears",
            amount=1_000.0,
            balance_after=12_000.0,
            performed_by=performer_id,
            member_id=member_id,
            description="Arriéré Alice — 12/2025",
            contribution_month=12,
            contribution_year=2025,
        ),
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob Treasurer",
        members={member_id: "Alice"},
    )
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.kind == "arrears"
    assert detail.member_name == "Alice"
    assert detail.member_count is None
    # balance_after = max ; balance_before = balance_after - total
    assert detail.balance_after == 17_000.0
    assert detail.amount == 6_000.0
    assert detail.balance_before == 11_000.0
    # Mois triés (année, mois) croissant : 12/2025, 02/2026, 03/2026.
    assert detail.months is not None
    assert [(m.month, m.year) for m in detail.months] == [
        (12, 2025),
        (2, 2026),
        (3, 2026),
    ]
    # Lignes triées dans le même ordre.
    assert [(L.month, L.year) for L in detail.lines] == [
        (12, 2025),
        (2, 2026),
        (3, 2026),
    ]
    # Chaque ligne porte le nom du membre.
    assert all(L.member_name == "Alice" for L in detail.lines)
    # Description auto-générée pour un arriéré → note null.
    assert detail.note is None


# ─────────────────────────────────────────────────────────────────────────────
# 5 — Dépense : lines vide, balance_before = balance_after + montant
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_expense_has_empty_lines_and_note_full() -> None:
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    project_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="expense",
            amount=5_000.0,
            balance_after=20_000.0,
            performed_by=performer_id,
            project_id=project_id,
            description="Achat de fournitures pour la réunion annuelle",
        )
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob Treasurer",
        project_title="Réunion annuelle",
    )
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.kind == "expense"
    assert detail.lines == []
    # dépense : balance_before = balance_after + montant
    assert detail.balance_before == 25_000.0
    assert detail.project_title == "Réunion annuelle"
    # Pour une dépense la note est la description complète (obligatoire client).
    assert detail.note == "Achat de fournitures pour la réunion annuelle"


# ─────────────────────────────────────────────────────────────────────────────
# 6 — Init : lines vide, balance_before null
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_init_has_null_balance_before_and_null_note() -> None:
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="init",
            amount=50_000.0,
            balance_after=50_000.0,
            performed_by=performer_id,
            description="Initialisation de la caisse : 50 000 FCFA",
        )
    ]
    db = _OpSession(rows=rows, performer_name="Bob Treasurer")
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.kind == "init"
    assert detail.lines == []
    # init : pas de « solde avant ».
    assert detail.balance_before is None
    # Description auto-générée → note null.
    assert detail.note is None


# ─────────────────────────────────────────────────────────────────────────────
# 7 — reference = 8 premiers caractères de l'id, en majuscules
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_reference_is_first_8_uppercase() -> None:
    gk = uuid.UUID("abcdef12-3456-7890-abcd-ef1234567890")
    rows = [
        _row(
            tx_id=gk,
            kind="deposit",
            amount=100.0,
            balance_after=100.0,
            member_id=uuid.uuid4(),
        )
    ]
    db = _OpSession(rows=rows, performer_name="X", members={rows[0].member_id: "Alice"})
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.reference == "ABCDEF12"
    assert len(detail.reference) == 8


# ─────────────────────────────────────────────────────────────────────────────
# 8 — note : dépôt auto-généré → null ; dépôt saisi → description
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_deposit_auto_description_hides_note() -> None:
    """Description générée par ``confirm_deposit`` → note = null."""
    gk = uuid.uuid4()
    member_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="deposit",
            amount=3_000.0,
            balance_after=13_000.0,
            member_id=member_id,
            description="Cotisation de Alice — 3,000 FCFA",
            contribution_month=7,
            contribution_year=2026,
        )
    ]
    db = _OpSession(rows=rows, performer_name="Bob", members={member_id: "Alice"})
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))
    assert detail.note is None


async def test_get_operation_deposit_auto_contribution_description_hides_note() -> None:
    """Description générée par le service ``contributions`` → note = null."""
    gk = uuid.uuid4()
    member_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="deposit",
            amount=5_000.0,
            balance_after=15_000.0,
            member_id=member_id,
            description="Cotisation Alice — 07/2026",
            contribution_month=7,
            contribution_year=2026,
        )
    ]
    db = _OpSession(rows=rows, performer_name="Bob", members={member_id: "Alice"})
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))
    assert detail.note is None


# ─────────────────────────────────────────────────────────────────────────────
# 9 — Membre supprimé : member_name = null, pas d'erreur
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_handles_deleted_member_gracefully() -> None:
    """Membre supprimé entre l'opération et la lecture → member_name null."""
    gk = uuid.uuid4()
    ghost_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="deposit",
            amount=1_000.0,
            balance_after=5_000.0,
            member_id=ghost_id,
            contribution_month=3,
            contribution_year=2026,
        )
    ]
    # Pas de membre dans ``members`` : lookup renverra vide.
    db = _OpSession(rows=rows, performer_name="Bob", members={})
    svc = TreasuryService(db)

    detail = await svc.get_operation(str(gk))

    assert detail.member_name is None
    assert detail.lines[0].member_name is None
    assert detail.lines[0].month == 3
    assert detail.lines[0].year == 2026


async def test_get_operation_family_with_one_deleted_member_sorts_null_last() -> None:
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    m_awa = uuid.uuid4()
    ghost_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=1_000.0,
            balance_after=11_000.0,
            performed_by=performer_id,
            member_id=ghost_id,
            family_name="Diallo",
            contribution_month=7,
            contribution_year=2026,
        ),
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=1_000.0,
            balance_after=10_000.0,
            performed_by=performer_id,
            member_id=m_awa,
            family_name="Diallo",
            contribution_month=7,
            contribution_year=2026,
        ),
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob",
        members={m_awa: "Awa"},  # ghost_id absent
    )
    svc = TreasuryService(db)
    detail = await svc.get_operation(str(gk))

    # Awa en premier (nom connu), puis la ligne « membre supprimé » (None).
    assert [L.member_name for L in detail.lines] == ["Awa", None]


# ─────────────────────────────────────────────────────────────────────────────
# 10 — Nombre de requêtes constant
# ─────────────────────────────────────────────────────────────────────────────


async def test_get_operation_query_count_is_bounded_for_family() -> None:
    """Famille à N membres : 3 requêtes (rows + performer + members)."""
    gk = uuid.uuid4()
    member_ids = [uuid.uuid4() for _ in range(5)]
    performer_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=uuid.uuid4(),
            kind="family",
            amount=1_000.0,
            balance_after=10_000.0 + i * 1_000.0,
            performed_by=performer_id,
            member_id=mid,
            family_name="Diallo",
            contribution_month=7,
            contribution_year=2026,
        )
        for i, mid in enumerate(member_ids)
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob",
        members={mid: f"Membre {i}" for i, mid in enumerate(member_ids)},
    )
    svc = TreasuryService(db)
    await svc.get_operation(str(gk))

    # 1 (lignes) + 1 (performer) + 1 (bulk membres) = 3, indépendant de N.
    assert len(db.executed) == 3, f"Attendu 3 requêtes, obtenu {len(db.executed)} (indice de N+1)"


async def test_get_operation_query_count_is_bounded_for_expense_with_project() -> None:
    """Dépense liée à un projet : 3 requêtes (rows + performer + project)."""
    gk = uuid.uuid4()
    performer_id = uuid.uuid4()
    project_id = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="expense",
            amount=2_000.0,
            balance_after=8_000.0,
            performed_by=performer_id,
            project_id=project_id,
            description="Achat fournitures bureau",
        )
    ]
    db = _OpSession(
        rows=rows,
        performer_name="Bob",
        project_title="Fournitures",
    )
    svc = TreasuryService(db)
    await svc.get_operation(str(gk))

    # 1 (lignes) + 1 (performer) + 1 (projet) = 3.
    assert len(db.executed) == 3


async def test_get_operation_query_count_is_bounded_for_init() -> None:
    """Init sans membre ni projet : 2 requêtes (rows + performer)."""
    gk = uuid.uuid4()
    rows = [
        _row(
            tx_id=gk,
            kind="init",
            amount=50_000.0,
            balance_after=50_000.0,
        )
    ]
    db = _OpSession(rows=rows, performer_name="Bob")
    svc = TreasuryService(db)
    await svc.get_operation(str(gk))

    assert len(db.executed) == 2
