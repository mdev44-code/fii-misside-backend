import hashlib
import hmac
import json
import secrets
import uuid as _uuid
from datetime import UTC, datetime

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domains.auth.schemas import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterFromGroupRequest,
    RegisterFromInviteRequest,
    ResetPasswordRequest,
    SessionItemResponse,
    TokenResponse,
    VerifyResetCodeRequest,
)
from app.domains.auth.sessions import absolute_ttl_seconds, session_store
from app.domains.members.schemas import GroupInviteValidationResponse
from app.infrastructure.cache.redis import (
    CacheKeys,
    cache_delete,
    cache_exists,
    cache_get,
    cache_incr,
    cache_set,
    cache_ttl,
)
from app.infrastructure.database.models import AuditLog, GroupInvitation, Member
from app.infrastructure.email.sender import send_password_reset_email
from app.infrastructure.security.jwt import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token_allow_expired,
    decode_token,
)
from app.shared.enums import AuditAction, MemberStatus, Role
from app.shared.exceptions import (
    BusinessRuleError,
    ConflictError,
    ForbiddenError,
    InvalidTokenError,
    NotFoundError,
    RateLimitError,
    UnauthorizedError,
)
from app.shared.phone import canonicalize_phone, clean_phone

_hasher = PasswordHasher()
# ── Réinitialisation de mot de passe ─────────────────────────────────────────
_PWD_RESET_CODE_TTL = 5 * 60  # code OTP valable 5 minutes
_PWD_RESET_TOKEN_TTL = 10 * 60  # reset_token valable 10 minutes
_PWD_RESET_COOLDOWN = 60  # anti-spam : délai entre deux demandes (s)
_MAX_CODE_ATTEMPTS = 5  # tentatives max avant blocage
# Plafond quotidien d'OTP par email : empêche un attaquant de saturer la
# boîte d'un membre ou d'épuiser notre quota SMTP. Répondre génériquement
# (anti-énumération) : on ne dit JAMAIS que la limite a été atteinte.
_PWD_RESET_DAILY_MAX = 5
_PWD_RESET_DAILY_TTL = 24 * 3600

# ── Limitation des tentatives de connexion ───────────────────────────────────
# 5 échecs consécutifs sur un identifiant (normalisé en minuscules) → blocage
# de 15 minutes. Le message et le comportement sont identiques pour un
# identifiant inconnu : on ne révèle jamais si un compte existe.
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_BLOCK_TTL = 15 * 60
_LOGIN_GENERIC_ERROR = "Identifiant ou mot de passe incorrect"
_LOGIN_INACTIVE_MSG = "Votre compte est inactif ou suspendu. Contactez l'administrateur."
_LOGIN_RATE_LIMIT_MSG = "Trop de tentatives de connexion. Réessayez dans quelques minutes."

# ── Rotation du refresh token ────────────────────────────────────────────────
# Tolérance pour laisser deux onglets converger : si le jti PRÉCÉDENT est
# présenté pendant cette fenêtre après la rotation, on ne refait pas de
# rotation et on renvoie le jeton de rafraîchissement courant.
_REFRESH_ROTATION_GRACE_SECONDS = 10


def _hash_identifier(identifier: str) -> str:
    """sha256 d'un identifiant déjà normalisé (strip + lower).

    L'identifiant brut (téléphone, email) n'est jamais stocké en clair
    dans Redis — seul son empreinte sert de clé.
    """
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except VerifyMismatchError:
        return False
    except (VerificationError, InvalidHashError) as e:
        raise ValueError(f"Hash invalide : {e}") from e


class AuthService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ─────────────────────────────────────────────────────────────────────────
    # LOGIN
    # ─────────────────────────────────────────────────────────────────────────

    async def login(
        self,
        data: LoginRequest,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResponse:
        # Normalisation de l'identifiant :
        #  - un email a déjà été strip().lower() par LoginRequest ;
        #  - un numéro passe par canonicalize_phone(PHONE_DEFAULT_REGION) pour
        #    que la forme locale et la forme internationale partagent la même
        #    clé de limiteur et retrouvent le même membre en base.
        #  - si la canonicalisation échoue, on garde la forme nettoyée pour
        #    hacher le compteur (cohérence entre deux saisies équivalentes)
        #    et on continue dans le flux générique « inconnu ».
        lookup_identifier, counter_identifier = self._normalize_login_identifier(data.identifier)
        id_hash = _hash_identifier(counter_identifier)
        block_key = CacheKeys.login_block(id_hash)
        attempts_key = CacheKeys.login_attempts(id_hash)

        # Verrou actif ? → 429 avec Retry-After, sans toucher au compteur.
        block_ttl = await cache_ttl(block_key)
        if block_ttl > 0:
            raise RateLimitError(message=_LOGIN_RATE_LIMIT_MSG, retry_after=block_ttl)

        member = (
            await self._get_by_identifier(lookup_identifier)
            if lookup_identifier is not None
            else None
        )

        # Le mot de passe est-il correct ? (identifiant inconnu → False)
        password_ok = member is not None and verify_password(member.password_hash, data.password)

        if not password_ok:
            # Mauvais mot de passe — ou identifiant inconnu : même message,
            # même compteur. L'API ne révèle pas si un compte existe tant
            # que le mot de passe n'a pas été deviné.
            attempts = await cache_incr(attempts_key, _LOGIN_BLOCK_TTL)
            if attempts >= _LOGIN_MAX_ATTEMPTS:
                await cache_set(block_key, "1", _LOGIN_BLOCK_TTL)
                await cache_delete(attempts_key)
                raise RateLimitError(
                    message=_LOGIN_RATE_LIMIT_MSG,
                    retry_after=_LOGIN_BLOCK_TTL,
                )
            raise UnauthorizedError(_LOGIN_GENERIC_ERROR)

        # Mot de passe correct — mais le compte doit aussi être actif.
        # On NE remet PAS le compteur à zéro et on NE crée AUCUNE session :
        # un compte suspendu/inactif qui retrouve ses identifiants ne doit
        # pas pouvoir « blanchir » un compteur monté par un attaquant, et
        # il ne doit pas non plus se voir ouvrir de session.
        if member.status != MemberStatus.ACTIVE:
            raise UnauthorizedError(_LOGIN_INACTIVE_MSG)

        # Succès complet : on peut nettoyer le compteur pour cet identifiant.
        await cache_delete(attempts_key)

        tokens = await self._create_tokens_for(member, user_agent=user_agent)
        await self._log(member.id, AuditAction.LOGIN, "member", member.id, ip_address)
        return tokens

    # ─────────────────────────────────────────────────────────────────────────
    # REFRESH
    # ─────────────────────────────────────────────────────────────────────────

    async def refresh(self, refresh_token: str) -> TokenResponse:
        payload = decode_token(refresh_token, expected_type="refresh")
        member_id = payload.get("sub")
        sid = payload.get("sid")
        jti = payload.get("jti")
        if not member_id or not sid or not jti:
            # Un refresh token sans sid vient d'un client d'avant la migration
            # vers les sessions par appareil — on force la reconnexion.
            raise InvalidTokenError("Refresh token obsolète. Veuillez vous reconnecter.")

        session = await session_store.get(sid)
        if session is None:
            # Session expirée par inactivité ou révoquée explicitement.
            raise InvalidTokenError("Session expirée ou révoquée. Veuillez vous reconnecter.")

        # Durée de vie absolue depuis created_at : au-delà, refresh refusé.
        age_seconds = (datetime.now(UTC) - session.created_at).total_seconds()
        if age_seconds >= absolute_ttl_seconds():
            await session_store.revoke(sid, member_id=session.member_id)
            raise InvalidTokenError(
                "Durée maximale de session atteinte. Veuillez vous reconnecter."
            )

        # Détection de réutilisation : tout jti autre que le courant,
        # ou que le précédent dans la fenêtre de tolérance, compte comme
        # compromission. On révoque la session entière (fail-closed).
        within_grace = (
            jti == session.refresh_jti_previous
            and session.last_rotation_at is not None
            and (datetime.now(UTC) - session.last_rotation_at).total_seconds()
            <= _REFRESH_ROTATION_GRACE_SECONDS
        )
        if jti != session.refresh_jti and not within_grace:
            await session_store.revoke(sid, member_id=session.member_id)
            raise InvalidTokenError("Réutilisation de refresh token détectée. Session révoquée.")

        # Tolérance : si le jti PRÉCÉDENT est présenté très vite après la
        # rotation, on ne refait pas de rotation et on renvoie le jeton
        # courant pour que deux onglets convergent.
        if within_grace:
            member = await self._load_member(session.member_id)
            self._ensure_active(member)
            if str(member.role) != session.role:
                # Rôle changé en base : on considère la session obsolète.
                await session_store.revoke(sid, member_id=session.member_id)
                raise InvalidTokenError("Rôle modifié. Veuillez vous reconnecter.")
            access_token = create_access_token(
                subject=str(member.id),
                sid=sid,
                extra_claims={"role": member.role, "name": member.full_name},
            )
            return TokenResponse(
                access_token=access_token,
                refresh_token=self._rebuild_refresh(member_id, sid, session.refresh_jti),
                member_id=str(member.id),
                full_name=member.full_name,
                role=member.role,
            )

        # Cas normal : jti courant → rotation.
        member = await self._load_member(session.member_id)
        self._ensure_active(member)
        if str(member.role) != session.role:
            await session_store.revoke(sid, member_id=session.member_id)
            raise InvalidTokenError("Rôle modifié. Veuillez vous reconnecter.")

        new_jti = str(_uuid.uuid4())
        new_refresh = create_refresh_token(subject=str(member.id), sid=sid, jti=new_jti)
        await session_store.rotate_refresh(session, new_jti=new_jti)
        access_token = create_access_token(
            subject=str(member.id),
            sid=sid,
            extra_claims={"role": member.role, "name": member.full_name},
        )
        return TokenResponse(
            access_token=access_token,
            refresh_token=new_refresh,
            member_id=str(member.id),
            full_name=member.full_name,
            role=member.role,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # LOGOUT (session courante — tolérant à un access token expiré)
    # ─────────────────────────────────────────────────────────────────────────

    async def logout(self, refresh_token: str, ip_address: str | None = None) -> None:
        """Révoque la session identifiée par le refresh token du corps.

        On accepte un token dont ``exp`` est dépassé : il reste exploitable
        pour retrouver le ``sid`` à révoquer. En revanche, un jti ancien
        (ni le courant ni le précédent) est refusé : on ne révoque RIEN
        pour éviter qu'un attaquant qui aurait capté un vieux jeton ne
        puisse fermer la session courante légitime.
        """
        try:
            payload = decode_refresh_token_allow_expired(refresh_token)
        except InvalidTokenError:
            return
        sid = payload.get("sid")
        jti = payload.get("jti")
        member_id = payload.get("sub")
        if not sid:
            return

        session = await session_store.get(sid)
        if session is None:
            # Session déjà expirée ou révoquée : rien à faire, idempotent.
            return

        # Seuls le jti courant ou le précédent identifient la session
        # courante : un jti ancien ne doit pas servir à tuer la session.
        if jti not in (session.refresh_jti, session.refresh_jti_previous):
            raise InvalidTokenError("Refresh token obsolète. Veuillez vous reconnecter.")

        effective_member_id = member_id or session.member_id
        await session_store.revoke(sid, member_id=effective_member_id)
        if effective_member_id:
            try:
                member_uuid = _uuid.UUID(effective_member_id)
            except (TypeError, ValueError):
                return
            await self._log(member_uuid, AuditAction.LOGOUT, "member", member_uuid, ip_address)

    async def logout_all(self, member: Member, ip_address: str | None = None) -> int:
        """Révoque toutes les sessions du membre connecté."""
        count = await session_store.revoke_all_for_member(str(member.id))
        await self._log(member.id, AuditAction.LOGOUT, "member", member.id, ip_address)
        return count

    # ─────────────────────────────────────────────────────────────────────────
    # SESSIONS — liste et révocation unitaire
    # ─────────────────────────────────────────────────────────────────────────

    async def list_sessions(
        self,
        member: Member,
        current_sid: str,
    ) -> list[SessionItemResponse]:
        sessions = await session_store.list_for_member(str(member.id))
        return [
            SessionItemResponse(
                id=s.public_id,
                user_agent=s.user_agent,
                created_at=s.created_at.isoformat(),
                last_seen=s.last_seen.isoformat(),
                is_current=(s.sid == current_sid),
            )
            for s in sessions
        ]

    async def revoke_session(self, member: Member, public_id: str) -> None:
        sessions = await session_store.list_for_member(str(member.id))
        target = next((s for s in sessions if s.public_id == public_id), None)
        if target is None:
            raise NotFoundError("Session")
        if target.member_id != str(member.id):
            # Garde-fou : jamais atteint car list_for_member filtre déjà, mais
            # on refuse explicitement toute tentative de révocation croisée.
            raise ForbiddenError("Vous ne pouvez révoquer que vos propres sessions.")
        await session_store.revoke(target.sid, member_id=str(member.id))

    # ─────────────────────────────────────────────────────────────────────────
    # INSCRIPTION DEPUIS INVITATION PERSONNELLE
    # ─────────────────────────────────────────────────────────────────────────

    async def register_from_invite(
        self,
        data: RegisterFromInviteRequest,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """
        Crée le compte depuis une invitation personnelle (one-time token).

        IMPORTANT : on ne rappelle PAS self.login() après flush() car le membre
        n'est pas encore commis en BDD à ce stade — _get_by_identifier() ne le
        trouverait pas et retournerait None → UnauthorizedError.

        On génère les tokens directement depuis l'objet membre en mémoire
        via _create_tokens_for(), exactement comme login() mais sans requête BDD.
        """
        # 1. Vérifie et décode le token Redis
        cached_value = await cache_get(CacheKeys.invitation_token(data.token))
        if not cached_value:
            raise InvalidTokenError(
                "Ce lien d'invitation est invalide ou a expiré. "
                "Demandez un nouveau lien à l'administrateur."
            )

        try:
            token_data = json.loads(cached_value)
        except (json.JSONDecodeError, TypeError):
            raise InvalidTokenError("Token d'invitation corrompu.")

        if token_data.get("type") != "personal":
            raise InvalidTokenError("Ce lien est un lien groupé. Utilisez le bon format d'URL.")

        try:
            role = Role(token_data.get("role", "member"))
        except ValueError:
            role = Role.MEMBER

        # 2. Unicité téléphone
        existing_phone = await self._db.execute(
            select(Member).where(Member.phone_number == data.phone_number)
        )
        if existing_phone.scalar_one_or_none():
            raise ConflictError(f"Un compte avec le numéro {data.phone_number} existe déjà.")

        # 3. Unicité email
        if data.email:
            existing_email = await self._db.execute(
                select(Member).where(Member.email == data.email)
            )
            if existing_email.scalar_one_or_none():
                raise ConflictError(f"Un compte avec l'email {data.email} existe déjà.")

        # 4. Crée le membre
        member = Member(
            full_name=data.full_name,
            phone_number=data.phone_number,
            email=data.email,
            role=role,
            status=MemberStatus.ACTIVE,
            password_hash=hash_password(data.password),
            invitation_token=None,
            joined_at=datetime.now(UTC),
        )
        self._db.add(member)
        await self._db.flush()  # génère l'UUID sans commit

        # 5. Invalide le token (one-time use)
        await cache_delete(CacheKeys.invitation_token(data.token))

        # 6. Génère les tokens DIRECTEMENT depuis l'objet en mémoire
        # (pas de requête BDD → pas de problème de visibilité pré-commit)
        tokens = await self._create_tokens_for(member, user_agent=user_agent)
        await self._log(member.id, AuditAction.CREATE, "member", member.id)

        return tokens

    # ─────────────────────────────────────────────────────────────────────────
    # INSCRIPTION DEPUIS INVITATION GROUPÉE
    # ─────────────────────────────────────────────────────────────────────────

    async def register_from_group(
        self,
        data: RegisterFromGroupRequest,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """
        Crée un compte depuis un lien d'invitation groupée.

        Le lien vit en base (``group_invitations``) : on le verrouille au niveau
        ligne (``SELECT ... FOR UPDATE``) le temps de vérifier et d'incrémenter
        ``use_count`` pour qu'il ne puisse pas être épuisé deux fois en parallèle.

        Un lien de groupe ne confère JAMAIS autre chose que ``Role.MEMBER`` :
        la colonne ``default_role`` du lien est ignorée ici, par défense en
        profondeur (la création du lien le refuse déjà, mais un lien historique
        pourrait porter un autre rôle).
        """
        result = await self._db.execute(
            select(GroupInvitation)
            .where(GroupInvitation.token == data.group_token)
            .with_for_update()
        )
        invite = result.scalar_one_or_none()

        if invite is None:
            raise InvalidTokenError("Ce lien d'invitation groupée est invalide ou a expiré.")

        now = datetime.now(UTC)
        if not invite.is_active:
            raise InvalidTokenError("Ce lien d'invitation a été désactivé par l'administrateur.")
        if invite.expires_at < now:
            raise InvalidTokenError(
                "Ce lien d'invitation a expiré. Demandez un nouveau lien à l'administrateur."
            )
        if invite.max_uses is not None and invite.use_count >= invite.max_uses:
            raise BusinessRuleError(
                "Ce lien d'invitation a atteint son nombre maximum "
                f"d'utilisations ({invite.max_uses})."
            )

        existing_phone = await self._db.execute(
            select(Member).where(Member.phone_number == data.phone_number)
        )
        if existing_phone.scalar_one_or_none():
            raise ConflictError(f"Un compte avec le numéro {data.phone_number} existe déjà.")

        if data.email:
            existing_email = await self._db.execute(
                select(Member).where(Member.email == data.email)
            )
            if existing_email.scalar_one_or_none():
                raise ConflictError(f"Un compte avec l'email {data.email} existe déjà.")

        member = Member(
            full_name=data.full_name,
            phone_number=data.phone_number,
            email=data.email,
            role=Role.MEMBER,
            status=MemberStatus.ACTIVE,
            password_hash=hash_password(data.password),
            invitation_token=None,
            joined_at=now,
        )
        self._db.add(member)
        invite.use_count += 1
        await self._db.flush()

        tokens = await self._create_tokens_for(member, user_agent=user_agent)
        await self._log(member.id, AuditAction.CREATE, "member", member.id)

        return tokens

    # ─────────────────────────────────────────────────────────────────────────
    # VALIDATION TOKEN DE GROUPE
    # ─────────────────────────────────────────────────────────────────────────

    async def validate_group_token(self, token: str) -> GroupInviteValidationResponse:
        """Vérifie qu'un token de groupe est encore utilisable.

        Appelé par ``GET /auth/group-invite/{token}`` avant l'affichage du
        formulaire d'inscription. Lit uniquement (pas de ``FOR UPDATE``) :
        une réponse « valide » ne garantit pas la disponibilité au moment de
        l'inscription, c'est la route POST qui tranche sous verrou.

        ``default_role`` est systématiquement ``"member"`` : un lien de groupe
        ne peut conférer que ce rôle, quelle que soit la valeur historique
        stockée sur la ligne.
        """
        result = await self._db.execute(
            select(GroupInvitation).where(GroupInvitation.token == token)
        )
        invite = result.scalar_one_or_none()

        if invite is None:
            return GroupInviteValidationResponse(
                is_valid=False,
                default_role=Role.MEMBER.value,
                label=None,
                expires_at="",
                message="Ce lien d'invitation est invalide ou n'existe pas.",
            )

        if not invite.is_active:
            return GroupInviteValidationResponse(
                is_valid=False,
                default_role=Role.MEMBER.value,
                label=invite.label,
                expires_at=invite.expires_at.isoformat(),
                message="Ce lien d'invitation a été désactivé par l'administrateur.",
            )

        if invite.expires_at < datetime.now(UTC):
            return GroupInviteValidationResponse(
                is_valid=False,
                default_role=Role.MEMBER.value,
                label=invite.label,
                expires_at=invite.expires_at.isoformat(),
                message="Ce lien d'invitation a expiré. "
                "Demandez un nouveau lien à l'administrateur.",
            )

        if invite.max_uses is not None and invite.use_count >= invite.max_uses:
            return GroupInviteValidationResponse(
                is_valid=False,
                default_role=Role.MEMBER.value,
                label=invite.label,
                expires_at=invite.expires_at.isoformat(),
                message="Ce lien d'invitation a atteint son nombre maximum "
                f"d'utilisations ({invite.max_uses}).",
            )

        return GroupInviteValidationResponse(
            is_valid=True,
            default_role=Role.MEMBER.value,
            label=invite.label,
            expires_at=invite.expires_at.isoformat(),
            message="Lien valide. Vous pouvez créer votre compte.",
        )

    # ─────────────────────────────────────────────────────────────────────────
    # CHANGEMENT DE MOT DE PASSE
    # ─────────────────────────────────────────────────────────────────────────

    async def change_password(
        self,
        member: Member,
        data: ChangePasswordRequest,
        current_sid: str | None,
    ) -> None:
        """Change le mot de passe et révoque toutes les sessions sauf celle
        actuellement utilisée (le membre vient de prouver qu'il la contrôle)."""
        if not verify_password(member.password_hash, data.current_password):
            raise UnauthorizedError("Mot de passe actuel incorrect")
        if verify_password(member.password_hash, data.new_password):
            raise BusinessRuleError("Le nouveau mot de passe doit être différent de l'ancien")
        member.password_hash = hash_password(data.new_password)
        await session_store.revoke_all_for_member(
            str(member.id),
            except_sid=current_sid,
        )
        await self._log(member.id, AuditAction.UPDATE, "member", member.id)

    # ─────────────────────────────────────────────────────────────────────────
    # MOT DE PASSE OUBLIÉ — Étape 1 : demande de code
    # ─────────────────────────────────────────────────────────────────────────

    async def request_password_reset(self, data: ForgotPasswordRequest) -> dict:
        """
        Génère un code OTP à 6 chiffres et l'envoie par email.
        Retourne toujours la même réponse (anti-énumération).
        """
        email = data.email
        generic = {"expires_in_minutes": _PWD_RESET_CODE_TTL // 60}

        member = await self._get_by_email(email)

        if not member or member.status != MemberStatus.ACTIVE or not member.email:
            return generic

        # Anti-spam : pas plus d'un envoi par minute
        cooldown_key = CacheKeys.password_reset_cooldown(email)
        if await cache_exists(cooldown_key):
            return generic

        # Plafond sur 24 h : 5 OTP maximum par email. On incrémente AVANT
        # d'envoyer pour que les requêtes concurrentes partagent le compteur,
        # et on répond avec la même enveloppe générique en cas de dépassement :
        # un attaquant ne distingue pas « envoyé » de « quota atteint ».
        daily_count = await cache_incr(
            CacheKeys.password_reset_daily(email),
            _PWD_RESET_DAILY_TTL,
        )
        if daily_count > _PWD_RESET_DAILY_MAX:
            return generic

        # Génère le code à 6 chiffres (zéros en tête possibles)
        code = f"{secrets.randbelow(1_000_000):06d}"
        payload = json.dumps({"code": code, "member_id": str(member.id)})

        await cache_set(CacheKeys.password_reset_code(email), payload, _PWD_RESET_CODE_TTL)
        await cache_set(cooldown_key, "1", _PWD_RESET_COOLDOWN)
        await cache_delete(CacheKeys.password_reset_attempts(email))

        await send_password_reset_email(member.email, member.full_name, code)
        await self._log(member.id, AuditAction.UPDATE, "member", member.id)
        return generic

    # ─────────────────────────────────────────────────────────────────────────
    # MOT DE PASSE OUBLIÉ — Étape 2 : vérification du code
    # ─────────────────────────────────────────────────────────────────────────

    async def verify_reset_code(self, data: VerifyResetCodeRequest) -> dict:
        """
        Vérifie le code OTP. Si correct, émet un reset_token à usage unique.
        Bloqué après 5 tentatives.
        """
        email = data.email
        code_key = CacheKeys.password_reset_code(email)
        attempts_key = CacheKeys.password_reset_attempts(email)

        cached = await cache_get(code_key)
        if not cached:
            raise BusinessRuleError("Code invalide ou expiré. Veuillez recommencer.")

        attempts = await cache_incr(attempts_key, _PWD_RESET_CODE_TTL)
        if attempts > _MAX_CODE_ATTEMPTS:
            await cache_delete(code_key)
            await cache_delete(attempts_key)
            raise BusinessRuleError("Trop de tentatives. Veuillez redemander un code.")

        info = json.loads(cached)
        # Comparaison à temps constant (anti timing-attack)
        if not hmac.compare_digest(str(info["code"]), data.code):
            remaining = _MAX_CODE_ATTEMPTS - attempts
            raise BusinessRuleError(
                f"Code incorrect. Il vous reste {max(remaining, 0)} tentative(s)."
            )

        # Code correct → token à usage unique
        reset_token = secrets.token_urlsafe(32)
        await cache_set(
            CacheKeys.password_reset_token(reset_token),
            info["member_id"],
            _PWD_RESET_TOKEN_TTL,
        )
        await cache_delete(code_key)
        await cache_delete(attempts_key)

        return {
            "reset_token": reset_token,
            "expires_in_minutes": _PWD_RESET_TOKEN_TTL // 60,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # MOT DE PASSE OUBLIÉ — Étape 3 : nouveau mot de passe
    # ─────────────────────────────────────────────────────────────────────────

    async def reset_password(self, data: ResetPasswordRequest) -> None:
        """
        Réinitialise le mot de passe via le reset_token et révoque TOUTES
        les sessions du membre (déconnexion globale).
        """
        member_id = await cache_get(CacheKeys.password_reset_token(data.reset_token))
        if not member_id:
            raise InvalidTokenError("Session de réinitialisation expirée. Veuillez recommencer.")

        result = await self._db.execute(select(Member).where(Member.id == member_id))
        member = result.scalar_one_or_none()
        if not member:
            raise NotFoundError("Membre")

        if verify_password(member.password_hash, data.new_password):
            raise BusinessRuleError("Le nouveau mot de passe doit être différent de l'ancien.")

        member.password_hash = hash_password(data.new_password)

        # Token consommé + déconnexion globale
        await cache_delete(CacheKeys.password_reset_token(data.reset_token))
        await session_store.revoke_all_for_member(str(member.id))
        await self._log(member.id, AuditAction.UPDATE, "member", member.id)

    # ─────────────────────────────────────────────────────────────────────────
    # MÉTHODES PRIVÉES
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _normalize_login_identifier(identifier: str) -> tuple[str | None, str]:
        """Prépare l'identifiant du login pour le limiteur et pour la BDD.

        Retourne ``(lookup, counter)`` où :
          - ``lookup`` est la valeur à comparer en BDD (``None`` si la saisie
            ressemble à un numéro mais ne peut pas être canonicalisée : on
            ne risque pas un match improbable, on tombe dans « inconnu ») ;
          - ``counter`` est la valeur à hacher pour la clé du limiteur. On
            veut que ``77 123 45 67`` et ``+221771234567`` tombent sur la
            même clé — donc on utilise la forme E.164 quand on l'a, et à
            défaut le texte nettoyé (espaces insécables inclus) pour que
            deux saisies équivalentes du même numéro invalide se cumulent.

        Un email a déjà été strip().lower() par ``LoginRequest`` : on ne le
        retouche pas ici.
        """
        if "@" in identifier:
            return identifier, identifier

        try:
            canonical = canonicalize_phone(
                identifier,
                default_region=settings.phone_default_region,
            )
        except ValueError:
            return None, clean_phone(identifier)
        return canonical, canonical

    async def _get_by_identifier(self, identifier: str) -> Member | None:
        """Cherche un membre par téléphone OU email."""
        result = await self._db.execute(
            select(Member).where(
                or_(
                    Member.phone_number == identifier,
                    Member.email == identifier,
                )
            )
        )
        return result.scalar_one_or_none()

    async def _get_by_email(self, email: str) -> Member | None:
        """Cherche un membre par email uniquement."""
        result = await self._db.execute(select(Member).where(Member.email == email))
        return result.scalar_one_or_none()

    async def _load_member(self, member_id: str) -> Member:
        result = await self._db.execute(select(Member).where(Member.id == member_id))
        member = result.scalar_one_or_none()
        if not member:
            raise NotFoundError("Membre")
        return member

    @staticmethod
    def _ensure_active(member: Member) -> None:
        if member.status != MemberStatus.ACTIVE:
            raise UnauthorizedError(_LOGIN_INACTIVE_MSG)

    @staticmethod
    def _rebuild_refresh(member_id: str, sid: str, jti: str) -> str:
        return create_refresh_token(subject=member_id, sid=sid, jti=jti)

    async def _create_tokens_for(
        self,
        member: Member,
        *,
        user_agent: str | None = None,
    ) -> TokenResponse:
        """
        Ouvre une nouvelle session Redis pour ``member`` et génère la paire
        access/refresh associée. Appelée par login() et par les flux
        d'inscription (avant commit BDD : on travaille sur l'objet en mémoire).
        """
        jti = str(_uuid.uuid4())
        session = await session_store.create(
            member_id=str(member.id),
            role=str(member.role),
            user_agent=user_agent,
            refresh_jti=jti,
        )
        access_token = create_access_token(
            subject=str(member.id),
            sid=session.sid,
            extra_claims={"role": member.role, "name": member.full_name},
        )
        refresh_token = create_refresh_token(subject=str(member.id), sid=session.sid, jti=jti)
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            member_id=str(member.id),
            full_name=member.full_name,
            role=member.role,
        )

    async def _log(
        self,
        member_id,
        action: AuditAction,
        entity_type: str,
        entity_id,
        ip_address: str | None = None,
    ) -> None:
        """Enregistre une action dans les audit_logs."""
        log = AuditLog(
            member_id=member_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            ip_address=ip_address,
        )
        self._db.add(log)
