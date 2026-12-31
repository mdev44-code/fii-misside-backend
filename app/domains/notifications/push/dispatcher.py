"""push/dispatcher.py — Planification des envois en arrière-plan.

Le dispatcher découple **ce qu'on envoie** (texte, destinataires) de
**quand on l'envoie** (hors de la boucle de la requête, après que
l'appelant a committé). Les ``BackgroundTasks`` de Starlette tournent
AVANT la clôture de ``get_db`` : le ``session.commit()`` implicite de
cette dépendance se produit APRÈS les tâches. Le router appelant doit
donc faire ``await db.commit()`` LUI-MÊME avant ``add_task`` — comme
dans ``families/router.py`` et désormais ``treasury/router.py`` — pour
que le push ne reflète jamais un état qu'un rollback pourrait annuler.

Règle principale : jamais un appel bloquant ni une levée d'exception
depuis une tâche de push ne doit faire échouer l'opération métier. On
ouvre une nouvelle session, on attrape les erreurs, et on repart.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from app.config import settings
from app.domains.notifications.push.service import WebPushService
from app.infrastructure.database.session import AsyncSessionLocal


async def push_to_members(member_ids: Iterable[str | uuid.UUID], body: str) -> None:
    """Pousse ``body`` à tous les membres actifs listés.

    Tâche d'arrière-plan : ouvre sa propre session pour n'allonger
    aucune transaction. En cas d'erreur BDD ou réseau, le log suffit —
    la fonctionnalité doit rester silencieuse quand elle échoue.
    """
    if not settings.push_enabled:
        return

    try:
        ids: list[uuid.UUID] = []
        for mid in member_ids:
            try:
                ids.append(mid if isinstance(mid, uuid.UUID) else uuid.UUID(str(mid)))
            except (ValueError, AttributeError):
                continue
        if not ids:
            return

        async with AsyncSessionLocal() as db:
            service = WebPushService(db)
            subs = await service.list_active_subscriptions_for_members(ids)

        # Envoi et nettoyage gérés par le service lui-même.
        async with AsyncSessionLocal() as db:
            service = WebPushService(db)
            await service.send_to_subscriptions(subs, body)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ Push dispatcher : échec silencieux ({type(exc).__name__}: {exc})")


async def push_to_all_active(body: str) -> None:
    """Pousse ``body`` à TOUS les membres actifs qui ont un abonnement."""
    if not settings.push_enabled:
        return

    try:
        async with AsyncSessionLocal() as db:
            service = WebPushService(db)
            subs = await service.list_active_subscriptions()

        async with AsyncSessionLocal() as db:
            service = WebPushService(db)
            await service.send_to_subscriptions(subs, body)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ Push dispatcher : échec silencieux ({type(exc).__name__}: {exc})")
