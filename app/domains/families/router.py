from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_member
from app.domains.families.schemas import (
    AddFamilyMembersRequest,
    CreateFamilyRequest,
    FamilyContributionRequest,
    UpdateFamilyRequest,
)
from app.domains.families.service import FamilyService
from app.domains.notifications.push import dispatcher as push_dispatcher
from app.domains.notifications.push import service as push_service
from app.infrastructure.database.session import get_db
from app.infrastructure.security.permissions import (
    require_admin,
    require_admin_or_manager,
    require_treasurer,
)
from app.shared.response import success_response

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────────────
# GET /families — Liste de toutes les familles
# ─────────────────────────────────────────────────────────────────────────────


@router.get("")
async def list_families(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Retourne toutes les familles avec leurs membres. Accessible à tous."""
    service = FamilyService(db)
    families = await service.list_families()

    return success_response(
        data=[f.model_dump() for f in families],
        message=f"{len(families)} famille(s) trouvée(s)",
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /families — Créer une famille
# ─────────────────────────────────────────────────────────────────────────────


@router.post("", dependencies=[Depends(require_admin_or_manager)])
async def create_family(
    data: CreateFamilyRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Crée une nouvelle famille. Réservé aux admins et managers."""
    service = FamilyService(db)
    family = await service.create_family(data, created_by=current_member)
    await db.commit()

    return success_response(
        data=family.model_dump(),
        message=f"Famille '{family.name}' créée avec succès",
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /families/{id} — Détail d'une famille
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/{family_id}")
async def get_family(
    family_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = FamilyService(db)
    family = await service.get_family(family_id)

    return success_response(
        data=family.model_dump(),
        message=f"Famille '{family.name}'",
    )


# ─────────────────────────────────────────────────────────────────────────────
# PATCH /families/{id} — Modifier une famille
# ─────────────────────────────────────────────────────────────────────────────


@router.patch("/{family_id}", dependencies=[Depends(require_admin_or_manager)])
async def update_family(
    family_id: str,
    data: UpdateFamilyRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = FamilyService(db)
    family = await service.update_family(family_id, data)
    await db.commit()

    return success_response(
        data=family.model_dump(),
        message=f"Famille '{family.name}' mise à jour",
    )


# ─────────────────────────────────────────────────────────────────────────────
# DELETE /families/{id} — Supprimer une famille
# ─────────────────────────────────────────────────────────────────────────────


@router.delete("/{family_id}", dependencies=[Depends(require_admin)])
async def delete_family(
    family_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = FamilyService(db)
    await service.delete_family(family_id)
    await db.commit()

    return success_response(
        data=None,
        message="Famille supprimée avec succès",
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /families/{id}/members — Ajouter des membres
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/{family_id}/members", dependencies=[Depends(require_admin_or_manager)])
async def add_family_members(
    family_id: str,
    data: AddFamilyMembersRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = FamilyService(db)
    family = await service.add_members(family_id, data)
    await db.commit()

    return success_response(
        data=family.model_dump(),
        message=f"Membre(s) ajouté(s) à la famille '{family.name}'",
    )


# ─────────────────────────────────────────────────────────────────────────────
# DELETE /families/{id}/members/{member_id} — Retirer un membre
# ─────────────────────────────────────────────────────────────────────────────


@router.delete("/{family_id}/members/{member_id}", dependencies=[Depends(require_admin_or_manager)])
async def remove_family_member(
    family_id: str,
    member_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = FamilyService(db)
    family = await service.remove_member(family_id, member_id)
    await db.commit()

    return success_response(
        data=family.model_dump(),
        message=f"Membre retiré de la famille '{family.name}'",
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /families/{id}/contribution — Cotisation familiale
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/{family_id}/contribution", dependencies=[Depends(require_treasurer)])
async def add_family_contribution(
    family_id: str,
    data: FamilyContributionRequest,
    background_tasks: BackgroundTasks,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Enregistre une cotisation pour toute une famille.

    Le comptable saisit le montant total reçu ; la plateforme le divise
    équitablement entre les membres actifs de la famille et crée une
    cotisation individuelle pour chacun.
    """
    # Injecte le family_id depuis l'URL dans le body
    data.family_id = family_id

    service = FamilyService(db)
    result = await service.add_family_contribution(data, treasurer=current_member)
    await db.commit()

    # Push post-commit : même formule que les cotisations individuelles,
    # montant = total reçu pour la famille (le détail par membre reste
    # dans la carte in-app).
    background_tasks.add_task(
        push_dispatcher.push_to_all_active,
        push_service.contribution_text(result.total_amount),
    )

    return success_response(
        data=result.model_dump(),
        message=result.message,
    )
