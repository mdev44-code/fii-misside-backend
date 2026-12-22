from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.archives.schemas import ArchiveResponse, UpdateArchiveRequest
from app.infrastructure.database.models import Archive, Member
from app.infrastructure.storage.s3 import delete_archive, upload_archive
from app.shared.exceptions import NotFoundError


class ArchiveService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    # ─────────────────────────────────────────────────────────────────────────
    # UPLOAD
    # ─────────────────────────────────────────────────────────────────────────

    async def upload_archive(
        self,
        title: str,
        file_content: bytes,
        content_type: str,
        filename: str,
        uploaded_by: Member,
    ) -> ArchiveResponse:
        """
        Upload un fichier vers R2 et crée l'entrée en base de données.

        Le type (image/audio/video/document) est détecté automatiquement
        depuis le MIME type fourni par le navigateur.
        """
        archive_id = str(uuid.uuid4())

        # Upload vers R2
        file_url, file_type = await upload_archive(
            archive_id=archive_id,
            file_content=file_content,
            content_type=content_type,
            filename=filename,
        )

        # Crée l'entrée en base
        archive = Archive(
            id=uuid.UUID(archive_id),
            title=title.strip(),
            file_type=file_type,
            file_url=file_url,
            original_filename=filename,
            file_size=len(file_content),
            mime_type=content_type,
            uploaded_by=uploaded_by.id,
        )
        self._db.add(archive)
        await self._db.flush()

        return ArchiveResponse.from_model(
            archive,
            uploaded_by_name=uploaded_by.full_name,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # LECTURE
    # ─────────────────────────────────────────────────────────────────────────

    async def get_archive(self, archive_id: str) -> ArchiveResponse:
        archive = await self._get_archive_or_404(archive_id)
        uploaded_by_name = await self._get_uploader_name(archive)
        return ArchiveResponse.from_model(archive, uploaded_by_name)

    async def list_archives(
        self,
        file_type: str | None = None,
    ) -> list[ArchiveResponse]:
        """
        Liste toutes les archives, avec filtre optionnel par type.
        Triées par date de création décroissante.
        """
        query = select(Archive).order_by(Archive.created_at.desc())

        if file_type:
            query = query.where(Archive.file_type == file_type)

        result = await self._db.execute(query)
        archives = result.scalars().all()

        responses = []
        for archive in archives:
            name = await self._get_uploader_name(archive)
            responses.append(ArchiveResponse.from_model(archive, name))

        return responses

    # ─────────────────────────────────────────────────────────────────────────
    # MODIFICATION
    # ─────────────────────────────────────────────────────────────────────────

    async def update_archive(
        self,
        archive_id: str,
        data: UpdateArchiveRequest,
    ) -> ArchiveResponse:
        """Met à jour uniquement le titre et/ou la description."""
        archive = await self._get_archive_or_404(archive_id)

        if data.title is not None:
            archive.title = data.title.strip()

        if data.description is not None:
            archive.description = data.description

        await self._db.flush()
        await self._db.refresh(archive)

        uploaded_by_name = await self._get_uploader_name(archive)
        return ArchiveResponse.from_model(archive, uploaded_by_name)

    # ─────────────────────────────────────────────────────────────────────────
    # SUPPRESSION
    # ─────────────────────────────────────────────────────────────────────────

    async def delete_archive(self, archive_id: str) -> None:
        """Supprime l'archive en base ET le fichier sur R2."""
        archive = await self._get_archive_or_404(archive_id)

        # Supprime le fichier sur R2 d'abord (silencieux si déjà absent)
        await delete_archive(archive.file_url)

        await self._db.delete(archive)
        await self._db.flush()

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS PRIVÉS
    # ─────────────────────────────────────────────────────────────────────────

    async def _get_archive_or_404(self, archive_id: str) -> Archive:
        try:
            aid = uuid.UUID(archive_id)
        except ValueError as exc:
            raise NotFoundError("Archive", archive_id) from exc

        result = await self._db.execute(select(Archive).where(Archive.id == aid))
        archive = result.scalar_one_or_none()
        if not archive:
            raise NotFoundError("Archive", archive_id)
        return archive

    async def _get_uploader_name(self, archive: Archive) -> str | None:
        if not archive.uploaded_by:
            return None
        result = await self._db.execute(
            select(Member.full_name).where(Member.id == archive.uploaded_by)
        )
        return result.scalar_one_or_none()
