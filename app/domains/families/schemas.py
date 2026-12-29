from __future__ import annotations

from pydantic import BaseModel, field_validator

# ─────────────────────────────────────────────────────────────────────────────
# REQUÊTES
# ─────────────────────────────────────────────────────────────────────────────


class CreateFamilyRequest(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Le nom de la famille ne peut pas être vide")
        return v


class UpdateFamilyRequest(BaseModel):
    name: str | None = None

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("Le nom de la famille ne peut pas être vide")
        return v


class AddFamilyMembersRequest(BaseModel):
    """Ajoute un ou plusieurs membres à une famille."""

    member_ids: list[str]

    @field_validator("member_ids")
    @classmethod
    def at_least_one(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("Au moins un membre_id est requis")
        return v


class FamilyContributionRequest(BaseModel):
    """
    Enregistre une cotisation pour toute une famille.

    Le comptable saisit :
    - family_id  : la famille qui cotise
    - total_amount : somme totale reçue. Optionnel en mode fixe (la
                     plateforme le calcule à partir des catégories des
                     membres encore éligibles). Obligatoire en mode
                     libre. Si fourni en fixe et différent du calcul,
                     la demande est refusée.
    - contribution_month / year : optionnels (défaut = mois courant)

    La plateforme divise total_amount par le nombre de membres actifs
    de la famille et crée une Contribution individuelle pour chacun.
    """

    family_id: str
    total_amount: float | None = None
    contribution_month: int | None = None
    contribution_year: int | None = None

    @field_validator("total_amount")
    @classmethod
    def amount_positive(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if v <= 0:
            raise ValueError("Le montant doit être supérieur à zéro")
        return v


# ─────────────────────────────────────────────────────────────────────────────
# RÉPONSES
# ─────────────────────────────────────────────────────────────────────────────


class FamilyMemberResponse(BaseModel):
    member_id: str
    full_name: str
    phone_number: str
    added_at: str


class FamilyResponse(BaseModel):
    id: str
    name: str
    member_count: int
    members: list[FamilyMemberResponse]
    created_by_name: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_model(
        cls, family, members_data: list[dict], created_by_name: str | None
    ) -> FamilyResponse:
        return cls(
            id=str(family.id),
            name=family.name,
            member_count=len(members_data),
            members=[FamilyMemberResponse(**m) for m in members_data],
            created_by_name=created_by_name,
            created_at=family.created_at.isoformat(),
            updated_at=family.updated_at.isoformat(),
        )


class FamilyContributionResponse(BaseModel):
    """Résultat d'une cotisation familiale enregistrée."""

    family_id: str
    family_name: str
    total_amount: float
    amount_per_member: float
    member_count: int
    contribution_month: int
    contribution_year: int
    contributions: list[dict]  # [{member_id, member_name, amount, status}]
    message: str
