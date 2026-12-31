"""push/router.py — Endpoints Web Push (membre connecté uniquement).

Routes :
  GET    /notifications/push/public-key      → clé publique VAPID + état
  POST   /notifications/push/subscriptions   → enregistrer un appareil
  DELETE /notifications/push/subscriptions   → supprimer son abonnement

Toutes les routes exigent ``get_current_member`` : un abonnement est
rattaché à son propriétaire, et seul lui peut le supprimer.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.dependencies import get_current_member
from app.domains.notifications.push.schemas import (
    PublicKeyResponse,
    SubscribeRequest,
    UnsubscribeRequest,
)
from app.domains.notifications.push.service import WebPushService
from app.infrastructure.database.session import get_db
from app.shared.response import success_response

router = APIRouter()


@router.get("/public-key")
async def get_public_key(
    current_member=Depends(get_current_member),
):
    """Renvoie la clé publique VAPID et l'état (``enabled``).

    Clé vide si push désactivé : le front peut lire ``enabled`` pour
    masquer son bouton d'activation sans deviner depuis le payload.
    """
    data = PublicKeyResponse(
        public_key=settings.vapid_public_key if settings.push_enabled else "",
        enabled=settings.push_enabled,
    )
    return success_response(data=data.model_dump())


@router.post("/subscriptions", status_code=status.HTTP_201_CREATED)
async def create_subscription(
    data: SubscribeRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Enregistre ou met à jour l'abonnement du membre connecté."""
    service = WebPushService(db)
    sub = await service.upsert_subscription(
        member_id=current_member.id,
        endpoint=data.endpoint,
        p256dh=data.keys.p256dh,
        auth=data.keys.auth,
    )
    return success_response(
        data={"id": str(sub.id)},
        message="Abonnement push enregistré",
    )


@router.delete("/subscriptions")
async def delete_subscription(
    data: UnsubscribeRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Supprime l'abonnement du membre connecté identifié par endpoint."""
    service = WebPushService(db)
    deleted = await service.delete_own_subscription(
        member_id=current_member.id,
        endpoint=data.endpoint,
    )
    if not deleted:
        return success_response(message="Abonnement introuvable")
    return success_response(message="Abonnement push supprimé")
