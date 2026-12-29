from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_member
from app.domains.contributions.schemas import (
    CreateCategoryRequest,
    SetCategoryMembersRequest,
    TreasurerAddContributionRequest,
    UpdateAssociationSettingsRequest,
    UpdateCategoryRequest,
)
from app.domains.contributions.service import ContributionService
from app.infrastructure.database.session import get_db
from app.infrastructure.security.permissions import require_treasurer
from app.shared.response import success_response

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────────────
# /contributions/declare — Déclaration par le membre connecté (laissée ouverte)
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/declare")
async def declare_contribution(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    result = await service.declare_contribution(current_member)

    return success_response(
        data=result.model_dump(),
        message=result.message,
    )


# ─────────────────────────────────────────────────────────────────────────────
# /contributions/status — Désormais réservé admin/trésorier
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/status", dependencies=[Depends(require_treasurer)])
async def get_monthly_status(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    month: int | None = Query(default=None, ge=1, le=12),
    year: int | None = Query(default=None, ge=2020),
):
    now = datetime.now(UTC)
    target_month = month or now.month
    target_year = year or now.year

    service = ContributionService(db)
    report = await service.get_monthly_report(target_month, target_year)

    return success_response(
        data=report.model_dump(),
        message=(
            f"Rapport de cotisation — "
            f"{target_month:02d}/{target_year} : "
            f"{report.confirmed_count}/{report.total_members} membres ont cotisé"
        ),
    )


# ─────────────────────────────────────────────────────────────────────────────
# /contributions/settings
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/settings", dependencies=[Depends(require_treasurer)])
async def get_settings(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    settings = await service.get_settings()

    return success_response(data=settings.model_dump())


@router.patch("/settings", dependencies=[Depends(require_treasurer)])
async def update_settings(
    data: UpdateAssociationSettingsRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    result = await service.update_settings(data, updated_by=current_member)
    await db.commit()

    mode_label = "fixe" if data.contribution_mode == "fixed" else "libre"
    message = f"Mode de cotisation mis à jour : {mode_label}"

    return success_response(
        data=result.model_dump(),
        message=message,
    )


# ─────────────────────────────────────────────────────────────────────────────
# CATÉGORIES DE COTISATION — admin/trésorier
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/categories", dependencies=[Depends(require_treasurer)])
async def list_categories(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    categories = await service.list_categories()
    return success_response(
        data=[c.model_dump() for c in categories],
        message=f"{len(categories)} catégorie(s) trouvée(s)",
    )


@router.post("/categories", dependencies=[Depends(require_treasurer)])
async def create_category(
    data: CreateCategoryRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    category = await service.create_category(data)
    await db.commit()
    return success_response(
        data=category.model_dump(),
        message=f"Catégorie '{category.name}' créée",
    )


@router.patch("/categories/{category_id}", dependencies=[Depends(require_treasurer)])
async def update_category(
    data: UpdateCategoryRequest,
    category_id: str = Path(...),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    category = await service.update_category(category_id, data)
    await db.commit()
    return success_response(
        data=category.model_dump(),
        message=f"Catégorie '{category.name}' mise à jour",
    )


@router.delete("/categories/{category_id}", dependencies=[Depends(require_treasurer)])
async def delete_category(
    category_id: str = Path(...),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    await service.delete_category(category_id)
    await db.commit()
    return success_response(data=None, message="Catégorie supprimée")


@router.put("/categories/{category_id}/members", dependencies=[Depends(require_treasurer)])
async def set_category_members(
    data: SetCategoryMembersRequest,
    category_id: str = Path(...),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    category = await service.set_category_members(category_id, data)
    await db.commit()
    return success_response(
        data=category.model_dump(),
        message=f"{len(data.member_ids)} membre(s) déplacé(s) vers '{category.name}'",
    )


@router.delete(
    "/categories/{category_id}/members/{member_id}",
    dependencies=[Depends(require_treasurer)],
)
async def remove_category_member(
    category_id: str = Path(...),
    member_id: str = Path(...),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    category = await service.remove_member_from_category(category_id, member_id)
    await db.commit()
    return success_response(
        data=category.model_dump(),
        message="Membre retiré de la catégorie",
    )


@router.get("/unclassified", dependencies=[Depends(require_treasurer)])
async def list_unclassified(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    response = await service.list_unclassified_members()
    return success_response(
        data=response.model_dump(),
        message=f"{len(response.members)} membre(s) sans catégorie",
    )


# ─────────────────────────────────────────────────────────────────────────────
# MOIS
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/months", dependencies=[Depends(require_treasurer)])
async def list_months(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    response = await service.list_months()
    return success_response(
        data=response.model_dump(),
        message=f"{len(response.months)} mois",
    )


@router.get(
    "/months/{year}/{month}",
    dependencies=[Depends(require_treasurer)],
)
async def get_month_detail(
    year: int = Path(..., ge=2020, le=2100),
    month: int = Path(..., ge=1, le=12),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    response = await service.get_month_detail(year, month)
    return success_response(data=response.model_dump())


# ─────────────────────────────────────────────────────────────────────────────
# POST /contributions — Enregistrement d'une cotisation (trésorier)
# ─────────────────────────────────────────────────────────────────────────────


@router.post("", dependencies=[Depends(require_treasurer)])
async def add_contribution(
    data: TreasurerAddContributionRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    contribution = await service.add_contribution_by_treasurer(
        data=data,
        treasurer=current_member,
    )
    await db.commit()

    return success_response(
        data=contribution.model_dump(),
        message=(
            f"Cotisation de {contribution.member_name} enregistrée "
            f"pour {contribution.contribution_month:02d}/{contribution.contribution_year}"
        ),
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /contributions/me — Mes cotisations
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/me")
async def get_my_contributions(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    contributions = await service.get_my_contributions(current_member)

    return success_response(
        data=[c.model_dump() for c in contributions],
        message=f"{len(contributions)} cotisation(s) trouvée(s)",
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /contributions/me/months — Mes mois (vue personnelle)
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/me/months")
async def get_my_months(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ContributionService(db)
    response = await service.get_my_months(current_member)
    return success_response(
        data=response.model_dump(),
        message=f"{len(response.months)} mois",
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /contributions — Toutes les cotisations (admin/trésorier)
# ─────────────────────────────────────────────────────────────────────────────


@router.get("", dependencies=[Depends(require_treasurer)])
async def list_contributions(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    member_id: str | None = Query(
        default=None,
        description="Filtrer par membre (UUID)",
    ),
    month: int | None = Query(
        default=None,
        ge=1,
        le=12,
        description="Filtrer par mois (1-12)",
    ),
    year: int | None = Query(
        default=None,
        ge=2020,
        le=2100,
        description="Filtrer par année (ex: 2026)",
    ),
):
    service = ContributionService(db)
    contributions = await service.list_contributions(
        member_id=member_id,
        month=month,
        year=year,
    )

    return success_response(
        data=[c.model_dump() for c in contributions],
        message=f"{len(contributions)} cotisation(s) trouvée(s)",
    )
