"""
archives/schemas.py — Schémas Pydantic pour le domaine Archives.
"""

from __future__ import annotations

from pydantic import BaseModel, field_validator

# Types de fichiers acceptés
VALID_FILE_TYPES = {"image", "audio", "video", "document"}


class UpdateArchiveRequest(BaseModel):
    """Modification des métadonnées d'une archive (pas du fichier lui-même)."""

    title: str | None = None

    @field_validator("title")
    @classmethod
    def title_not_empty(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("Le titre ne peut pas être vide")
        return v


class ArchiveResponse(BaseModel):
    id: str
    title: str
    file_type: str
    file_url: str
    original_filename: str
    file_size: int | None
    mime_type: str
    uploaded_by_name: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_model(
        cls,
        archive,
        uploaded_by_name: str | None = None,
    ) -> ArchiveResponse:
        return cls(
            id=str(archive.id),
            title=archive.title,
            file_type=archive.file_type,
            file_url=archive.file_url,
            original_filename=archive.original_filename,
            file_size=archive.file_size,
            mime_type=archive.mime_type,
            uploaded_by_name=uploaded_by_name,
            created_at=archive.created_at.isoformat(),
            updated_at=archive.updated_at.isoformat(),
        )
