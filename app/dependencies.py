"""
app/dependencies.py — Dépendances globales réutilisées dans tous les routers.

Une "dependency" FastAPI est une fonction injectée automatiquement
dans les routes via Depends(). Elle s'exécute avant le code de la route.

get_current_member est la dependency la plus importante :
elle vérifie le token JWT ET l'existence de la session Redis associée,
prolonge le TTL de la session sur les endpoints non passifs, puis
retourne le membre connecté.
"""

import uuid

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domains.auth.sessions import session_store
from app.infrastructure.database.session import get_db
from app.infrastructure.security.jwt import decode_token
from app.shared.enums import MemberStatus
from app.shared.exceptions import ForbiddenError, NotFoundError, UnauthorizedError

# HTTPBearer : extrait automatiquement le token du header Authorization.
# auto_error=True : si le header est absent → erreur 403 automatique
security = HTTPBearer(auto_error=True)


async def get_current_member(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """
    Dependency principale : valide le token + la session et retourne le membre.

    Étapes :
      1. Décode le JWT d'accès (sub, sid).
      2. Charge la session ``session:{sid}`` dans Redis — absente → 401.
         Un jeton sans ``sid`` est aussi refusé (clients d'avant la migration).
      3. Charge le membre depuis Postgres ; statut vérifié à chaque appel.
      4. Prolonge le TTL de la session sauf pour les endpoints passifs.

    Attache aussi ``request.state.sid`` pour que les services (changement
    de mot de passe, listage des sessions) sachent quelle session est
    actuellement utilisée.
    """
    from app.infrastructure.database.models import Member

    payload = decode_token(credentials.credentials, expected_type="access")
    member_id_str = payload.get("sub")
    sid = payload.get("sid")
    if not member_id_str or not sid:
        # Jeton sans sid : client encore en cache local avant la migration.
        # On le refuse volontairement — l'utilisateur se reconnecte une fois.
        raise UnauthorizedError("Session invalide. Veuillez vous reconnecter.")

    try:
        member_id = uuid.UUID(member_id_str)
    except ValueError as exc:
        raise UnauthorizedError("Token malformé") from exc

    session = await session_store.get(sid)
    if session is None:
        raise UnauthorizedError("Session expirée ou révoquée. Veuillez vous reconnecter.")
    if session.member_id != member_id_str:
        raise UnauthorizedError("Session invalide.")

    result = await db.execute(select(Member).where(Member.id == member_id))
    member = result.scalar_one_or_none()

    if not member:
        raise NotFoundError("Membre")

    if member.status != MemberStatus.ACTIVE:
        raise ForbiddenError("Votre compte est inactif ou suspendu. Contactez l'administrateur.")

    # Politique d'inactivité : les endpoints passifs (compteur de notifs,
    # interrogé en polling) n'allongent PAS le TTL ; les autres le remettent
    # à ``idle_ttl_seconds``.
    if request.url.path not in settings.passive_paths_set:
        await session_store.touch(session)

    # Partage ``sid`` avec les services via request.state.
    request.state.sid = sid

    return member
