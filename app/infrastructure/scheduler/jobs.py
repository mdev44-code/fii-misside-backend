"""
scheduler/jobs.py — Tâches automatiques planifiées.

Changement par rapport à la version précédente :
  Avant : boucle sur chaque membre → N notifications individuelles
  Maintenant : 1 seul broadcast → 1 ligne dans broadcast_notifications

Le scheduler ne s'occupe plus de savoir qui a cotisé ou pas.
Il envoie simplement un rappel commun à tout le monde, et uniquement
les jours listés dans ``settings.contribution_reminder_days``
(par défaut le 1er et le 10 de chaque mois).

Garde-fou d'idempotence : pendant un déploiement Render, l'ancienne et la
nouvelle instance peuvent coexister brièvement et déclencher le job deux
fois. Avant d'insérer la diffusion, on vérifie qu'aucune ligne du type
``contribution_reminder`` n'existe déjà dans la journée Africa/Dakar.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domains.contributions.dues import ensure_dues_from_sql
from app.domains.notifications.push import service as push_service
from app.domains.notifications.push.dispatcher import push_to_members
from app.domains.notifications.push.service import WebPushService
from app.domains.notifications.service import NotificationService
from app.infrastructure.database.models import BroadcastNotification
from app.infrastructure.database.session import AsyncSessionLocal
from app.shared.enums import NotificationType

_scheduler: AsyncIOScheduler | None = None
_DAKAR_TZ = ZoneInfo("Africa/Dakar")


async def _already_sent_today(db: AsyncSession) -> bool:
    """
    Vrai si une diffusion CONTRIBUTION_REMINDER a déjà été créée aujourd'hui
    (bornes du jour calculées en Africa/Dakar).

    S'appuie uniquement sur les champs existants (type + created_at) — aucune
    nouvelle table ni migration. Comme seul le scheduler produit ce type, la
    requête est suffisante pour bloquer un second déclenchement du jour.
    """
    now_dakar = datetime.now(_DAKAR_TZ)
    start = now_dakar.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)

    stmt = (
        select(BroadcastNotification.id)
        .where(
            BroadcastNotification.type == NotificationType.CONTRIBUTION_REMINDER.value,
            BroadcastNotification.created_at >= start,
            BroadcastNotification.created_at < end,
        )
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none() is not None


async def send_contribution_reminder_broadcast() -> None:
    """
    Envoie un rappel de cotisation broadcast (1 seule ligne en BDD).

    Exécuté uniquement les jours listés dans
    ``settings.contribution_reminder_days`` (par défaut le 1er et le 10
    de chaque mois). Le jour, le mois et l'année sont calculés en
    ``Africa/Dakar``.

    Ne fait rien si on n'est pas sur un jour planifié, ni si une
    diffusion existe déjà pour la journée en cours (jour Dakar).

    Logique simplifiée par rapport à l'ancienne version :
      - Plus de boucle sur les membres
      - Plus de vérification de qui a cotisé
      - Plus de montant dans le message, quel que soit le mode
      - 1 seul INSERT dans broadcast_notifications
      - Tous les membres verront le rappel à leur prochaine connexion
    """
    now_dakar = datetime.now(_DAKAR_TZ)
    reminder_days = set(settings.contribution_reminder_days)

    # Vérification du jour (en Africa/Dakar) : le trigger ne doit pas
    # être la seule garde si quelqu'un déclenche la fonction à la main.
    if now_dakar.day not in reminder_days:
        print(
            f"⏰ Rappel cotisation ignoré — "
            f"jour {now_dakar.day} hors des jours planifiés "
            f"({sorted(reminder_days)})."
        )
        return

    print(
        f"⏰ Lancement du broadcast rappel cotisation — "
        f"{now_dakar.strftime('%d/%m/%Y %H:%M')} (Africa/Dakar)"
    )

    created = False

    async with AsyncSessionLocal() as db:
        try:
            # Garde-fou : une diffusion du jour existe-t-elle déjà ?
            if await _already_sent_today(db):
                print(
                    "⏰ Rappel cotisation déjà envoyé aujourd'hui "
                    "(Africa/Dakar) — déclenchement ignoré."
                )
                return

            # 1 seul broadcast pour tout le monde — aucun montant dans
            # le texte, quel que soit le mode de cotisation.
            notification_service = NotificationService(db)
            await notification_service.send_contribution_reminder_broadcast(
                month=now_dakar.month,
                year=now_dakar.year,
            )

            await db.commit()
            created = True
            print("✅ Broadcast rappel cotisation créé avec succès")

        except Exception as e:
            await db.rollback()
            print(f"❌ Erreur dans le job de rappel : {e}")

    # Push UNIQUEMENT si le broadcast a été créé — jamais si le garde-fou
    # a bloqué le second déclenchement. Court-circuit si le canal Web Push
    # est désactivé (clés VAPID absentes) : on n'ouvre même pas de session
    # pour calculer la liste des destinataires. La panne du calcul ou de
    # l'envoi ne doit jamais faire échouer le job (le broadcast in-app est
    # déjà committé et c'est le canal autoritatif).
    if created and settings.push_enabled:
        try:
            async with AsyncSessionLocal() as db:
                push_svc = WebPushService(db)
                recipient_ids = await push_svc.list_reminder_recipient_ids(
                    month=now_dakar.month,
                    year=now_dakar.year,
                )
            if recipient_ids:
                await push_to_members(
                    recipient_ids,
                    push_service.reminder_text(now_dakar.month),
                )
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ Rappel push : échec silencieux ({type(e).__name__}: {e})")


async def run_ensure_dues() -> None:
    """Génère les échéances mensuelles manquantes.

    Exécuté le 1er de chaque mois à 00h05 (Africa/Dakar). Idempotent :
    deux passages le même jour ne créent pas de doublon.
    """
    print("⏰ Génération des échéances mensuelles…")
    async with AsyncSessionLocal() as db:
        try:
            await ensure_dues_from_sql(db)
            await db.commit()
            print("✅ Échéances mensuelles à jour")
        except Exception as e:
            await db.rollback()
            print(f"❌ Erreur dans le job d'échéances : {e}")


def start_scheduler() -> None:
    """
    Démarre le scheduler au démarrage de l'application.
    Appelé dans le lifespan de main.py.

    timezone="Africa/Dakar" : les horaires sont en heure locale Dakar
    (UTC+0 toute l'année, pas de changement d'heure)
    """
    global _scheduler

    _scheduler = AsyncIOScheduler(timezone="Africa/Dakar")

    reminder_days = sorted(set(settings.contribution_reminder_days))
    reminder_days_cron = ",".join(str(d) for d in reminder_days)

    _scheduler.add_job(
        func=send_contribution_reminder_broadcast,
        trigger=CronTrigger(
            day=reminder_days_cron,
            hour=settings.contribution_reminder_hour,
            minute=0,
        ),
        id="contribution_reminder_broadcast",
        name="Rappel cotisation mensuelle (broadcast)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    _scheduler.add_job(
        func=run_ensure_dues,
        trigger=CronTrigger(day=1, hour=0, minute=5),
        id="ensure_dues_monthly",
        name="Génération des échéances mensuelles (1er à 00h05)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    _scheduler.start()
    print(
        f"⏰ Scheduler démarré — "
        f"rappel cotisation broadcast à {settings.contribution_reminder_hour}h00 "
        f"(jours {reminder_days} de chaque mois, Africa/Dakar) ; "
        f"génération des échéances le 1er à 00h05"
    )


def stop_scheduler() -> None:
    """
    Arrête proprement le scheduler.
    Appelé dans le lifespan de main.py à l'arrêt de l'application.
    """
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        print("⏰ Scheduler arrêté")
