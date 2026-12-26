"""Montants : ``NaN`` et ``±inf`` doivent être refusés avant la BDD.

Côté PostgreSQL, un ``Numeric(12,2)`` reçu avec ``float('nan')`` peut
soit lever une exception peu claire, soit corrompre le solde. On coupe
en amont : le validateur Pydantic refuse toute valeur non finie.

On teste les schemas directement — c'est ce qui court-circuite la
construction d'un objet « Request » malveillant avant même qu'il
atteigne le service.
"""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from app.domains.contributions.schemas import (
    TreasurerAddContributionRequest,
    UpdateAssociationSettingsRequest,
)
from app.domains.treasury.schemas import (
    ConfirmDepositRequest,
    ExpenseRequest,
    InitBalanceRequest,
)

MEMBER_ID = "11111111-1111-1111-1111-111111111111"


# ─────────────────────────────────────────────────────────────────────────────
# Treasury
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_init_balance_rejects_non_finite(bad: float) -> None:
    with pytest.raises(ValidationError):
        InitBalanceRequest(initial_balance=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_confirm_deposit_rejects_non_finite(bad: float) -> None:
    with pytest.raises(ValidationError):
        ConfirmDepositRequest(member_id=MEMBER_ID, amount=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_expense_rejects_non_finite(bad: float) -> None:
    with pytest.raises(ValidationError):
        ExpenseRequest(amount=bad, description="dépense test")


# Valeurs valides : on ne doit RIEN casser sur le flux courant.
def test_init_balance_accepts_finite_positive() -> None:
    assert InitBalanceRequest(initial_balance=150_000.50).initial_balance == 150_000.50


def test_confirm_deposit_accepts_finite_positive() -> None:
    req = ConfirmDepositRequest(member_id=MEMBER_ID, amount=5_000)
    assert req.amount == 5_000


def test_expense_accepts_finite_positive() -> None:
    req = ExpenseRequest(amount=12_500, description="achat fournitures")
    assert req.amount == 12_500


# ─────────────────────────────────────────────────────────────────────────────
# Contributions
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_treasurer_add_contribution_rejects_non_finite(bad: float) -> None:
    with pytest.raises(ValidationError):
        TreasurerAddContributionRequest(member_id=MEMBER_ID, amount=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_association_settings_rejects_non_finite_fixed_amount(bad: float) -> None:
    with pytest.raises(ValidationError):
        UpdateAssociationSettingsRequest(contribution_mode="fixed", fixed_amount=bad)


def test_treasurer_add_contribution_accepts_none_amount() -> None:
    # En mode « free », le comptable peut omettre le montant : le
    # validateur doit laisser passer ``None`` sans tester la finitude.
    req = TreasurerAddContributionRequest(member_id=MEMBER_ID, amount=None)
    assert req.amount is None


def test_rejection_mentions_finite_requirement() -> None:
    """La raison du refus doit être lisible dans le payload d'erreur :
    sinon un développeur frontend ne saura pas pourquoi 42.0 passe et
    ``NaN`` échoue — et retentera l'envoi sans comprendre.
    """
    with pytest.raises(ValidationError) as exc_info:
        ExpenseRequest(amount=math.nan, description="dépense test")
    assert "fini" in str(exc_info.value).lower()
