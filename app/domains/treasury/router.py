"""
treasury/router.py — Endpoints HTTP pour la gestion de la caisse.

Contrôle d'accès :
  GET  /treasury/balance       → tous les membres (transparence)
  GET  /treasury/transactions  → tous les membres (transparence)
  POST /treasury/init          → comptable uniquement
  POST /treasury/deposit       → comptable uniquement
  POST /treasury/expense       → comptable uniquement

La transparence financière est un choix délibéré :
  tous les membres peuvent voir le solde et l'historique.
  Seul le comptable (+ admin) peut modifier.
"""

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_member
from app.domains.notifications.push import dispatcher as push_dispatcher
from app.domains.notifications.push import service as push_service
from app.domains.treasury.schemas import (
    ArrearsPaymentRequest,
    ConfirmDepositRequest,
    ExpenseRequest,
    InitBalanceRequest,
)
from app.domains.treasury.service import TreasuryService
from app.infrastructure.database.session import get_db
from app.infrastructure.security.permissions import require_treasurer
from app.shared.response import success_response

router = APIRouter()


@router.get("/balance")
async def get_balance(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Retourne le solde actuel de la caisse.
    Accessible à tous les membres.
    """
    service = TreasuryService(db)
    balance = await service.get_balance()

    return success_response(data=balance.model_dump())


@router.get("/summary")
async def get_summary(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Résumé agrégé de la caisse pour le dashboard :
      - cotisations (dépôts confirmés) du mois en cours UTC
      - total des dépenses confirmées (toutes dates confondues)

    Accessible à tous les membres (transparence financière).
    """
    service = TreasuryService(db)
    summary = await service.get_summary()

    return success_response(data=summary.model_dump())


@router.post("/init", dependencies=[Depends(require_treasurer)])
async def initialize_balance(
    data: InitBalanceRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Initialise la caisse avec le solde réel.
    Réservé au comptable et aux administrateurs.

    À utiliser une seule fois au démarrage pour synchroniser l'app
    avec l'argent déjà collecté avant la digitalisation.
    Toute tentative ultérieure est refusée (HTTP 409).
    """
    service = TreasuryService(db)
    balance = await service.initialize_balance(
        initial_balance=data.initial_balance,
        treasurer=current_member,
    )

    return success_response(
        data=balance.model_dump(),
        message=f"Caisse initialisée à {data.initial_balance:,.0f} FCFA",
    )


@router.get("/eligible", dependencies=[Depends(require_treasurer)])
async def get_eligible(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Liste les membres actifs qui n'ont pas encore cotisé ce mois,
    et pour chaque famille son id et son nombre de membres restants.

    Réservé au comptable et aux administrateurs (mêmes rôles que /deposit).
    """
    service = TreasuryService(db)
    eligible = await service.get_eligible()

    return success_response(data=eligible.model_dump())


@router.post("/deposit", dependencies=[Depends(require_treasurer)])
async def confirm_deposit(
    data: ConfirmDepositRequest,
    background_tasks: BackgroundTasks,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Confirme la réception d'un transfert Wave.
    Met à jour la caisse et confirme la cotisation du membre.
    Réservé au comptable et aux administrateurs.
    """
    service = TreasuryService(db)
    transaction = await service.confirm_deposit(
        data=data,
        treasurer=current_member,
    )

    # Commit AVANT de planifier le push : les ``BackgroundTasks`` de
    # Starlette tournent avant la clôture de ``get_db`` (donc avant son
    # ``session.commit()`` implicite), si bien que le push partirait sur
    # un état qui pourrait encore être annulé. On commit ici pour que le
    # push ne reflète que ce qui est réellement persisté. Si ``commit``
    # lève, les tâches de fond ne sont jamais ajoutées : pas de push.
    await db.commit()

    background_tasks.add_task(
        push_dispatcher.push_to_all_active,
        push_service.contribution_text(data.amount),
    )

    return success_response(
        data=transaction.model_dump(),
        message=(
            f"Dépôt de {data.amount:,.0f} FCFA confirmé. "
            f"Nouveau solde : {transaction.balance_after:,.0f} FCFA"
        ),
    )


@router.post("/expense", dependencies=[Depends(require_treasurer)])
async def record_expense(
    data: ExpenseRequest,
    background_tasks: BackgroundTasks,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Enregistre une dépense après retrait Wave physique.
    Réservé au comptable et aux administrateurs.
    """
    service = TreasuryService(db)
    transaction = await service.record_expense(
        data=data,
        treasurer=current_member,
    )

    # Même raison que ``confirm_deposit`` : on commit AVANT de planifier
    # la tâche de fond, pour que le push ne fuite jamais un état annulé.
    await db.commit()

    background_tasks.add_task(
        push_dispatcher.push_to_all_active,
        push_service.expense_text(data.amount),
    )

    return success_response(
        data=transaction.model_dump(),
        message=(
            f"Dépense de {data.amount:,.0f} FCFA enregistrée. "
            f"Nouveau solde : {transaction.balance_after:,.0f} FCFA"
        ),
    )


@router.get("/arrears", dependencies=[Depends(require_treasurer)])
async def get_arrears(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Liste les membres actifs ayant au moins un mois non cotisé,
    strictement antérieur au mois en cours, à partir du plus récent
    entre l'inscription du membre et l'initialisation de la caisse.

    Réservé au comptable et aux administrateurs (mêmes rôles que /deposit).
    """
    service = TreasuryService(db)
    arrears = await service.get_arrears()
    return success_response(data=arrears.model_dump())


@router.post("/arrears", dependencies=[Depends(require_treasurer)])
async def record_arrears(
    data: ArrearsPaymentRequest,
    background_tasks: BackgroundTasks,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Enregistre le paiement d'un ou plusieurs mois d'arriérés pour un
    membre actif. Verrou de caisse pris AVANT la lecture des cotisations.
    Refus TOTAL (aucune écriture) si un mois n'est pas dû, est futur,
    est antérieur au premier mois éligible, ou est en doublon.

    Réservé au comptable et aux administrateurs.
    """
    service = TreasuryService(db)
    result = await service.record_arrears(data=data, treasurer=current_member)

    # Commit AVANT la tâche de fond : même raison que ``confirm_deposit``.
    await db.commit()

    # Un seul push pour TOUTE l'opération d'arriérés (y compris si le mois
    # en cours est inclus via ``include_current``) — montant = total.
    background_tasks.add_task(
        push_dispatcher.push_to_all_active,
        push_service.arrears_text(result.total_amount),
    )

    return success_response(
        data=result.model_dump(),
        message=(
            f"Arriérés enregistrés : {result.total_amount:,.0f} FCFA sur "
            f"{len(result.transactions)} mois. Nouveau solde : "
            f"{result.balance_after:,.0f} FCFA"
        ),
    )


@router.get("/operations")
async def list_operations(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    kind: Literal["deposit", "arrears", "expense"] | None = Query(default=None),
    limit: int = Query(default=10, ge=1, le=50),
    cursor: str | None = Query(default=None),
):
    """Historique groupé : une opération = une action du trésorier.

    Accessible à tous les membres (mêmes droits que ``GET /treasury/transactions``).

    Paramètres :
      - ``kind``   : optionnel. ``deposit`` inclut les cotisations familiales.
                     Valeur hors ``deposit|arrears|expense`` → 422.
      - ``limit``  : 1 → 50, défaut 10.
      - ``cursor`` : opaque. Invalide → 422. Un groupe n'est jamais coupé
                     entre deux pages.
    """
    service = TreasuryService(db)
    page = await service.get_operations(kind=kind, limit=limit, cursor=cursor)
    return success_response(data=page.model_dump())


@router.get("/operations/{operation_id}")
async def get_operation(
    operation_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Détail d'une opération de l'historique groupé.

    Mêmes droits que ``GET /treasury/operations``.

    ``operation_id`` est la clé de groupe renvoyée par la liste
    (``coalesce(batch_id, id)``). ``operation_id`` mal formé → 422.
    Opération inconnue → 404.
    """
    service = TreasuryService(db)
    operation = await service.get_operation(operation_id)
    return success_response(data=operation.model_dump())


@router.get("/transactions")
async def list_transactions(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    # Query() : paramètres optionnels dans l'URL (?type=deposit&page=1)
    transaction_type: str | None = Query(default=None, alias="type"),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
):
    """
    Retourne l'historique paginé des transactions.
    Accessible à tous les membres.

    Paramètres URL optionnels :
      ?type=deposit   → seulement les dépôts
      ?type=expense   → seulement les dépenses
      ?page=2         → page 2
      ?per_page=50    → 50 par page (max 100)
    """
    service = TreasuryService(db)
    offset = (page - 1) * per_page

    transactions, total = await service.get_transactions(
        limit=per_page,
        offset=offset,
        transaction_type=transaction_type,
    )

    import math

    return success_response(
        data={
            "transactions": [t.model_dump() for t in transactions],
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": math.ceil(total / per_page) if total > 0 else 0,
        }
    )
