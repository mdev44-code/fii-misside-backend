from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_member
from app.domains.auth.schemas import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    MeResponse,
    RefreshRequest,
    RegisterFromGroupRequest,
    RegisterFromInviteRequest,
    ResetPasswordRequest,
    VerifyResetCodeRequest,
)
from app.domains.auth.service import AuthService
from app.infrastructure.database.session import get_db
from app.infrastructure.security.rate_limit import enforce_ip_rate_limit, get_client_ip
from app.shared.response import success_response

# APIRouter : un groupe de routes.
# prefix et tags sont ajoutés dans main.py au moment de l'inclusion.
router = APIRouter()


def _ua(request: Request) -> str | None:
    """Raccourci : user-agent du client, None si absent."""
    return request.headers.get("user-agent")


@router.post("/login")
async def login(
    data: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    await enforce_ip_rate_limit(request, "login")
    service = AuthService(db)
    ip = get_client_ip(request)
    tokens = await service.login(data, ip_address=ip, user_agent=_ua(request))
    return success_response(data=tokens.model_dump(), message="Connexion réussie")


# ─────────────────────────────────────────────────────────────────────────────
# GET /auth/group-invite/{token} — Valider un token de groupe (public)
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/group-invite/{token}")
async def validate_group_invite(
    token: str,
    db: AsyncSession = Depends(get_db),
):
    service = AuthService(db)
    result = await service.validate_group_token(token)
    return success_response(data=result.model_dump())


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/register-group — S'inscrire via lien groupé (public)
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/register-group")
async def register_from_group(
    data: RegisterFromGroupRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Crée un compte depuis un lien d'invitation groupée.
    Route publique. Le token reste valide après l'inscription.
    """
    await enforce_ip_rate_limit(request, "register-group")
    service = AuthService(db)
    tokens = await service.register_from_group(data, user_agent=_ua(request))
    return success_response(
        data=tokens.model_dump(),
        message="Compte créé avec succès. Bienvenue dans l'association !",
    )


@router.post("/refresh")
async def refresh_token(
    data: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    service = AuthService(db)
    tokens = await service.refresh(data.refresh_token)
    return success_response(data=tokens.model_dump(), message="Token renouvelé")


@router.post("/logout")
async def logout(
    data: LogoutRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Déconnexion de l'appareil courant.

    Volontairement sans ``Depends(get_current_member)`` : doit fonctionner
    même si le jeton d'accès est expiré. Le ``refresh_token`` envoyé dans
    le corps sert à retrouver la session à révoquer.
    """
    service = AuthService(db)
    ip = get_client_ip(request)
    await service.logout(data.refresh_token, ip_address=ip)
    await db.commit()
    return success_response(message="Déconnexion réussie")


@router.post("/logout-all")
async def logout_all(
    request: Request,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Révoque toutes les sessions du membre connecté (tous appareils)."""
    service = AuthService(db)
    ip = get_client_ip(request)
    count = await service.logout_all(current_member, ip_address=ip)
    await db.commit()
    return success_response(
        data={"revoked": count},
        message="Toutes vos sessions ont été révoquées.",
    )


@router.get("/sessions")
async def list_sessions(
    request: Request,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Liste les sessions actives du membre connecté."""
    service = AuthService(db)
    current_sid = getattr(request.state, "sid", "")
    sessions = await service.list_sessions(current_member, current_sid)
    return success_response(data=[s.model_dump() for s in sessions])


@router.delete("/sessions/{public_id}")
async def revoke_session(
    public_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Révoque une session précise du membre connecté (par id public court)."""
    service = AuthService(db)
    await service.revoke_session(current_member, public_id)
    return success_response(message="Session révoquée")


@router.post("/register")
async def register_from_invite(
    data: RegisterFromInviteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Crée un compte depuis un lien d'invitation personnelle.
    Route publique. Le token est à usage unique.
    """
    await enforce_ip_rate_limit(request, "register")
    service = AuthService(db)
    tokens = await service.register_from_invite(data, user_agent=_ua(request))
    return success_response(
        data=tokens.model_dump(),
        message="Compte créé avec succès. Bienvenue !",
    )


@router.put("/password")
async def change_password(
    data: ChangePasswordRequest,
    request: Request,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = AuthService(db)
    current_sid = getattr(request.state, "sid", None)
    await service.change_password(current_member, data, current_sid=current_sid)
    return success_response(message="Mot de passe modifié. Les autres sessions ont été fermées.")


@router.get("/me")
async def get_me(
    current_member=Depends(get_current_member),
):
    return success_response(
        data=MeResponse(
            id=str(current_member.id),
            full_name=current_member.full_name,
            phone_number=current_member.phone_number,
            email=current_member.email,
            role=current_member.role,
            status=current_member.status,
            joined_at=(current_member.joined_at.isoformat() if current_member.joined_at else None),
            profile_picture_url=current_member.profile_picture_url,
        ).model_dump()
    )


# ─────────────────────────────────────────────────────────────────────────────
# MOT DE PASSE OUBLIÉ (routes publiques — pas de get_current_member)
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/forgot-password")
async def forgot_password(
    data: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Étape 1 — Envoie un code OTP si un compte existe pour cet email."""
    await enforce_ip_rate_limit(request, "forgot-password")
    service = AuthService(db)
    result = await service.request_password_reset(data)
    return success_response(
        data=result,
        message=(
            "Si un compte est associé à cet email, un code de vérification vient d'être envoyé."
        ),
    )


@router.post("/verify-reset-code")
async def verify_reset_code(
    data: VerifyResetCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Étape 2 — Vérifie le code et renvoie un reset_token."""
    await enforce_ip_rate_limit(request, "verify-reset-code")
    service = AuthService(db)
    result = await service.verify_reset_code(data)
    return success_response(data=result, message="Code vérifié.")


@router.post("/reset-password")
async def reset_password(
    data: ResetPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Étape 3 — Définit le nouveau mot de passe."""
    await enforce_ip_rate_limit(request, "reset-password")
    service = AuthService(db)
    await service.reset_password(data)
    return success_response(
        message=("Mot de passe réinitialisé avec succès. Vous pouvez maintenant vous connecter."),
    )
