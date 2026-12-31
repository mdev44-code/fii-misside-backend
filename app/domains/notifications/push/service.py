"""push/service.py — Canal Web Push (VAPID + pywebpush).

Choix d'architecture :

  - Appel ``pywebpush.webpush`` (synchrone, bloquant I/O) exécuté via
    ``asyncio.to_thread`` pour ne pas bloquer la boucle async pendant
    qu'on parle au service push distant.
  - Chaque envoi est borné par ``asyncio.wait_for`` : un service push
    lent ne peut pas suspendre la diffusion d'un broadcast au-delà
    d'un délai configuré.
  - Les exceptions ``WebPushException`` portant un code 404 ou 410
    déclenchent la suppression de l'abonnement (abonné déconnecté
    définitivement ou endpoint recyclé).
  - Aucun log ne contient la clé privée VAPID ni l'endpoint complet :
    on tronque l'endpoint à ses 8 premiers caractères après le schéma
    pour garder une trace exploitable sans fuite.
  - Les textes émis sont volontairement neutres : aucun nom de membre,
    aucune description de dépense, aucun motif. La seule donnée variable
    est le montant (ou le mois pour les rappels).

Le service reste inerte si ``settings.push_enabled`` est faux : aucune
tentative n'est faite, aucune erreur n'est levée côté métier.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.database.models import (
    AssociationSettings,
    Contribution,
    Member,
    PushSubscription,
)
from app.infrastructure.database.session import AsyncSessionLocal
from app.shared.enums import ContributionStatus, MemberStatus

if TYPE_CHECKING:
    pass

# Délai maximal (secondes) pour UN envoi vers un service push. Les services
# push répondent en général en quelques centaines de millisecondes ; au-delà
# de 10 s c'est très probablement un endpoint mort — on coupe.
_SEND_TIMEOUT_SECONDS = 10

# TTL (secondes) poussé au service push : combien de temps il garde le
# message si l'appareil est hors-ligne. 24 h : au-delà le message n'a
# plus d'intérêt (prochain scheduler du jour ou prochaine action).
_PUSH_TTL_SECONDS = 24 * 3600

# Icône servie par l'application Angular (même chemin que le manifest).
_NOTIFICATION_ICON = "/assets/icons/web-app-manifest-192x192.png"
_NOTIFICATION_TITLE = "Fii Misside"


def _safe_endpoint(endpoint: str) -> str:
    """Tronque un endpoint pour les logs.

    Un endpoint push identifie DE FAÇON UNIQUE un appareil utilisateur ;
    le journaliser en entier reviendrait à publier une adresse d'envoi
    directement exploitable. On conserve seulement le schéma + 8
    premiers caractères de l'hôte pour diagnostiquer sans divulguer.
    """
    try:
        head, rest = endpoint.split("://", 1)
        return f"{head}://{rest[:8]}…"
    except ValueError:
        return "<endpoint-tronqué>"


@dataclass(frozen=True)
class _SubscriptionSnapshot:
    """Copie immuable d'une ligne ``push_subscriptions``.

    Le dispatcher travaille sur ces snapshots (détachés de toute session)
    pour pouvoir envoyer en arrière-plan sans retenir la session d'une
    requête HTTP.
    """

    id: uuid.UUID
    member_id: uuid.UUID
    endpoint: str
    p256dh: str
    auth: str


def build_notification_payload(body: str) -> str:
    """Construit le JSON attendu par le service worker Angular.

    Angular SwPush (``@angular/service-worker``) suit le format :
    ``{"notification": {"title": ..., "body": ..., ...}}``. L'action
    ``navigateLastFocusedOrOpen`` ouvre l'URL demandée en réutilisant
    un onglet existant s'il y en a un.
    """
    payload = {
        "notification": {
            "title": _NOTIFICATION_TITLE,
            "body": body,
            "icon": _NOTIFICATION_ICON,
            "data": {
                "onActionClick": {
                    "default": {
                        "operation": "navigateLastFocusedOrOpen",
                        "url": "/",
                    }
                }
            },
        }
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# ─────────────────────────────────────────────────────────────────────────────
# TEXTES — neutres, sans nom ni motif
# ─────────────────────────────────────────────────────────────────────────────

_MONTH_NAMES = (
    "",
    "Janvier",
    "Février",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Août",
    "Septembre",
    "Octobre",
    "Novembre",
    "Décembre",
)


def _format_amount(amount: float) -> str:
    """Formate un montant pour les textes push avec une espace entre les
    milliers (``5 000``) plutôt que la virgule anglo-saxonne.

    Utilisé uniquement pour le canal push : les notifications in-app
    conservent leur format d'origine.
    """
    return f"{amount:,.0f}".replace(",", " ")


def contribution_text(amount: float) -> str:
    """Cotisation individuelle ou familiale (même formule).

    Pas de nom de membre ni de famille — la carte in-app reste la source
    détaillée. Le push est une alerte, pas un détail.
    """
    return f"Nouvelle cotisation : {_format_amount(amount)} FCFA"


def arrears_text(amount: float) -> str:
    """Règlement d'arriérés — montant total du batch (un seul push)."""
    return f"Règlement arriéré : {_format_amount(amount)} FCFA"


def expense_text(amount: float) -> str:
    """Dépense enregistrée — aucun motif."""
    return f"Nouvelle dépense : {_format_amount(amount)} FCFA"


def reminder_text(month: int) -> str:
    """Rappel du 1er et du 10 du mois.

    ``month`` est validé : hors [1, 12] renvoie un texte dégradé plutôt
    que de lever une exception (le scheduler ne doit jamais planter).
    """
    name = _MONTH_NAMES[month] if 1 <= month <= 12 else "ce mois"
    return f"Pensez à cotiser pour {name} avant le 15"


# ─────────────────────────────────────────────────────────────────────────────
# Service
# ─────────────────────────────────────────────────────────────────────────────


class WebPushService:
    """Envoi Web Push + gestion des abonnements.

    Toutes les méthodes publiques restent sûres à appeler même si le
    canal est désactivé : elles court-circuitent silencieusement.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    @property
    def enabled(self) -> bool:
        return settings.push_enabled

    # ── Routes CRUD ──────────────────────────────────────────────────────

    async def upsert_subscription(
        self,
        *,
        member_id: uuid.UUID,
        endpoint: str,
        p256dh: str,
        auth: str,
    ) -> PushSubscription:
        """Crée ou met à jour l'abonnement identifié par ``endpoint``.

        Si un abonnement existe déjà pour cet endpoint (même appareil
        partagé entre deux membres par exemple), on le réattribue au
        membre connecté et on rafraîchit ses clés — c'est le même
        appareil, donc le seul destinataire légitime du push.
        """
        existing_result = await self._db.execute(
            select(PushSubscription).where(PushSubscription.endpoint == endpoint)
        )
        existing = existing_result.scalar_one_or_none()
        now = datetime.now(UTC)
        if existing is not None:
            existing.member_id = member_id
            existing.p256dh = p256dh
            existing.auth = auth
            existing.updated_at = now
            await self._db.flush()
            return existing

        sub = PushSubscription(
            member_id=member_id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
        )
        self._db.add(sub)
        await self._db.flush()
        return sub

    async def delete_own_subscription(
        self,
        *,
        member_id: uuid.UUID,
        endpoint: str,
    ) -> bool:
        """Supprime l'abonnement si c'est bien celui du membre connecté.

        Un membre ne peut supprimer QUE ses propres abonnements : on
        joint la contrainte sur ``member_id`` pour éviter qu'un token
        volé serve à effacer les abonnements de quelqu'un d'autre.
        """
        result = await self._db.execute(
            delete(PushSubscription).where(
                PushSubscription.endpoint == endpoint,
                PushSubscription.member_id == member_id,
            )
        )
        return (result.rowcount or 0) > 0

    # ── Lecture / éligibilité ────────────────────────────────────────────

    async def list_active_subscriptions_for_members(
        self,
        member_ids: list[uuid.UUID],
    ) -> list[_SubscriptionSnapshot]:
        """Snapshots des abonnements des membres actifs listés.

        Les membres non-actifs (pending, inactive, suspended) sont
        exclus par jointure : on ne pousse qu'aux adhérents actuels,
        même si une ligne d'abonnement traîne en base.
        """
        if not member_ids:
            return []
        result = await self._db.execute(
            select(
                PushSubscription.id,
                PushSubscription.member_id,
                PushSubscription.endpoint,
                PushSubscription.p256dh,
                PushSubscription.auth,
            )
            .join(Member, Member.id == PushSubscription.member_id)
            .where(
                PushSubscription.member_id.in_(member_ids),
                Member.status == MemberStatus.ACTIVE,
            )
        )
        return [
            _SubscriptionSnapshot(
                id=row.id,
                member_id=row.member_id,
                endpoint=row.endpoint,
                p256dh=row.p256dh,
                auth=row.auth,
            )
            for row in result.all()
        ]

    async def list_reminder_recipient_ids(
        self,
        *,
        month: int,
        year: int,
    ) -> list[uuid.UUID]:
        """Membres actifs restant à cotiser ce mois.

        Règles de la fonctionnalité :
          - exclut tout membre dont une cotisation CONFIRMED existe pour
            (month, year) — ce qui couvre AUSSI les cotisations générées
            par leur famille, puisque ``add_family_contribution`` crée
            une ``Contribution`` CONFIRMED par membre ;
          - en mode ``fixed``, exclut aussi les membres sans catégorie
            (``category_id IS NULL``) : ils n'ont pas d'échéance chiffrée,
            les rappeler reviendrait à leur demander un montant inconnu.
        """
        confirmed_subq = (
            select(Contribution.member_id)
            .where(
                Contribution.contribution_month == month,
                Contribution.contribution_year == year,
                Contribution.status == ContributionStatus.CONFIRMED,
            )
            .scalar_subquery()
        )

        stmt = select(Member.id).where(
            Member.status == MemberStatus.ACTIVE,
            Member.id.not_in(confirmed_subq),
        )

        settings_result = await self._db.execute(select(AssociationSettings))
        asso_settings = settings_result.scalar_one_or_none()
        mode = asso_settings.contribution_mode if asso_settings else "free"
        if mode == "fixed":
            stmt = stmt.where(Member.category_id.is_not(None))

        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def list_active_subscriptions(self) -> list[_SubscriptionSnapshot]:
        """Snapshots des abonnements de tous les membres actifs."""
        result = await self._db.execute(
            select(
                PushSubscription.id,
                PushSubscription.member_id,
                PushSubscription.endpoint,
                PushSubscription.p256dh,
                PushSubscription.auth,
            )
            .join(Member, Member.id == PushSubscription.member_id)
            .where(Member.status == MemberStatus.ACTIVE)
        )
        return [
            _SubscriptionSnapshot(
                id=row.id,
                member_id=row.member_id,
                endpoint=row.endpoint,
                p256dh=row.p256dh,
                auth=row.auth,
            )
            for row in result.all()
        ]

    # ── Envoi ────────────────────────────────────────────────────────────

    @staticmethod
    def _send_sync(
        subscription: _SubscriptionSnapshot,
        payload: str,
    ) -> None:
        """Appel ``pywebpush.webpush`` dans un thread (I/O bloquante).

        Import local : ``pywebpush`` tire ``cryptography`` — on ne veut
        pas payer l'import si le canal reste désactivé toute la vie du
        processus (tests, environnement sans push).
        """
        from pywebpush import WebPushException, webpush  # noqa: F401

        # ``timeout`` est propagé à ``requests`` par ``pywebpush`` : garde-
        # fou côté socket en complément de ``asyncio.wait_for`` autour du
        # thread. Sans lui, un service push qui tient la connexion ouverte
        # sans répondre finirait par être coupé seulement au niveau du thread,
        # laissant une socket pendante.
        webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {
                    "p256dh": subscription.p256dh,
                    "auth": subscription.auth,
                },
            },
            data=payload,
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": settings.vapid_subject},
            ttl=_PUSH_TTL_SECONDS,
            timeout=_SEND_TIMEOUT_SECONDS,
        )

    async def _send_one(
        self,
        subscription: _SubscriptionSnapshot,
        payload: str,
    ) -> tuple[bool, int | None]:
        """Envoie un push, retourne (succès, status_code éventuel).

        Les deux cas qui invalident l'abonnement :
          - 404 : endpoint inconnu du service push (déjà supprimé) ;
          - 410 : abonné désinscrit côté navigateur.
        Dans les deux cas on supprime la ligne — elle ne reviendra pas.
        """
        # Import local pour garder l'exception sous la main sans forcer
        # le chargement de pywebpush en module.
        from pywebpush import WebPushException

        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._send_sync, subscription, payload),
                timeout=_SEND_TIMEOUT_SECONDS,
            )
            return True, None
        except TimeoutError:
            print(f"⚠️ Push : délai dépassé pour {_safe_endpoint(subscription.endpoint)}")
            return False, None
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            print(
                "⚠️ Push : WebPushException "
                f"status={status} pour {_safe_endpoint(subscription.endpoint)}"
            )
            return False, status
        except Exception as exc:  # noqa: BLE001
            # Une panne du push ne doit jamais faire échouer une opération.
            print(
                "⚠️ Push : erreur inattendue "
                f"({type(exc).__name__}) pour "
                f"{_safe_endpoint(subscription.endpoint)}"
            )
            return False, None

    async def send_to_subscriptions(
        self,
        subscriptions: list[_SubscriptionSnapshot],
        body: str,
    ) -> None:
        """Pousse ``body`` à toutes les subs données puis nettoie.

        Appelé hors du cycle d'une requête HTTP — ouvre sa propre session
        pour supprimer les abonnements morts, ce qui évite d'allonger une
        transaction métier avec de l'I/O réseau.
        """
        if not self.enabled or not subscriptions:
            return

        payload = build_notification_payload(body)

        # Envois en parallèle, un par sub. ``return_exceptions=True`` est
        # inutile car ``_send_one`` attrape déjà tout.
        results = await asyncio.gather(*(self._send_one(sub, payload) for sub in subscriptions))

        to_delete: list[uuid.UUID] = [
            sub.id
            for sub, (_ok, status) in zip(subscriptions, results, strict=True)
            if status in (404, 410)
        ]
        now_ids: list[uuid.UUID] = [
            sub.id for sub, (ok, _status) in zip(subscriptions, results, strict=True) if ok
        ]

        if not to_delete and not now_ids:
            return

        # Nettoyage dans une session dédiée : les erreurs de BDD ici ne
        # doivent pas remonter (le push lui-même a déjà abouti).
        try:
            async with AsyncSessionLocal() as db:
                if to_delete:
                    await db.execute(
                        delete(PushSubscription).where(PushSubscription.id.in_(to_delete))
                    )
                if now_ids:
                    from sqlalchemy import update as sa_update

                    await db.execute(
                        sa_update(PushSubscription)
                        .where(PushSubscription.id.in_(now_ids))
                        .values(last_used_at=datetime.now(UTC))
                    )
                await db.commit()
        except SQLAlchemyError as exc:
            print(f"⚠️ Push : nettoyage post-envoi impossible ({exc})")
