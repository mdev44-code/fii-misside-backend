"""
scheduler/jobs.py — Tâches automatiques planifiées.

Changement par rapport à la version précédente :
  Avant : boucle sur chaque membre → N notifications individuelles
  Maintenant : 1 seul broadcast → 1 ligne dans broadcast_notifications

Le scheduler ne s'occupe plus de savoir qui a cotisé ou pas.
Il envoie simplement un rappel commun à tout le monde
entre le 1er et le 15 de chaque mois.

Garde-fou d'idempotence : pendant un déploiement Render, l'ancienne et la
nouvelle instance peuvent coexister brièvement et déclencher le job deux
fois. Avant d'insérer la diffusion, on vérifie qu'aucune ligne du type
``contribution_reminder`` n'existe déjà dans la journée Africa/Dakar.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domains.contributions.dues import ensure_dues_from_sql
from app.domains.notifications.service import NotificationService
from app.infrastructure.database.models import AssociationSettings, BroadcastNotification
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

    Exécuté chaque jour entre le 1er et le 15 du mois.
    Ne fait rien hors de cette période, ni si une diffusion existe déjà
    pour la journée en cours (jour Africa/Dakar).

    Logique simplifiée par rapport à l'ancienne version :
      - Plus de boucle sur les membres
      - Plus de vérification de qui a cotisé
      - 1 seul INSERT dans broadcast_notifications
      - Tous les membres verront le rappel à leur prochaine connexion
    """
    now = datetime.now(UTC)

    # Vérifie qu'on est dans la période de rappel (1er au 15)
    if not (
        settings.contribution_reminder_start_day
        <= now.day
        <= settings.contribution_reminder_end_day
    ):
        print(
            f"⏰ Rappel cotisation ignoré — "
            f"hors période (jour {now.day}, "
            f"période : {settings.contribution_reminder_start_day}"
            f"–{settings.contribution_reminder_end_day})"
        )
        return

    print(f"⏰ Lancement du broadcast rappel cotisation — {now.strftime('%d/%m/%Y %H:%M')}")

    async with AsyncSessionLocal() as db:
        try:
            # Garde-fou : une diffusion du jour existe-t-elle déjà ?
            if await _already_sent_today(db):
                print(
                    "⏰ Rappel cotisation déjà envoyé aujourd'hui "
                    "(Africa/Dakar) — déclenchement ignoré."
                )
                return

            # Charge le montant fixe si applicable (indicatif seulement).
            settings_result = await db.execute(select(AssociationSettings))
            asso_settings = settings_result.scalar_one_or_none()

            amount = None
            if asso_settings and asso_settings.contribution_mode == "fixed":
                if asso_settings.fixed_amount:
                    amount = float(asso_settings.fixed_amount)

            # 1 seul broadcast pour tout le monde
            notification_service = NotificationService(db)
            await notification_service.send_contribution_reminder_broadcast(
                month=now.month,
                year=now.year,
                amount=amount,
            )

            await db.commit()
            print("✅ Broadcast rappel cotisation créé avec succès")

        except Exception as e:
            await db.rollback()
            print(f"❌ Erreur dans le job de rappel : {e}")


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

    _scheduler.add_job(
        func=send_contribution_reminder_broadcast,
        trigger=CronTrigger(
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
        f"(jours {settings.contribution_reminder_start_day}"
        f"–{settings.contribution_reminder_end_day} de chaque mois) ; "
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
