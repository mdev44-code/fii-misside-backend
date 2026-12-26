from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_member
from app.domains.archives.schemas import UpdateArchiveRequest
from app.domains.archives.service import ArchiveService
from app.infrastructure.database.session import get_db
from app.infrastructure.security.permissions import require_admin, require_admin_or_manager
from app.infrastructure.storage.uploads import read_capped, verify_magic_bytes
from app.shared.exceptions import BusinessRuleError
from app.shared.response import success_response

router = APIRouter()

# Taille max : 100 Mo. On refuse plus tôt qu'avant (500 Mo) pour deux
# raisons : les plans Render ont une RAM contrainte, et un plafond plus
# bas réduit la surface d'un DoS par upload géant.
MAX_UPLOAD_SIZE = 100 * 1024 * 1024


# ─────────────────────────────────────────────────────────────────────────────
# GET /archives — Liste des archives
# ─────────────────────────────────────────────────────────────────────────────


@router.get("")
async def list_archives(
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    file_type: str | None = Query(
        default=None,
        description="Filtrer par type : image | audio | video | document",
    ),
):
    """
    Liste toutes les archives multimédia de l'association.
    Accessible à tous les membres connectés.
    Filtre optionnel par type de fichier.
    """
    service = ArchiveService(db)
    archives = await service.list_archives(file_type=file_type)

    return success_response(
        data=[a.model_dump() for a in archives],
        message=f"{len(archives)} archive(s) trouvée(s)",
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /archives/upload — Uploader un fichier
# ─────────────────────────────────────────────────────────────────────────────


@router.post("/upload", dependencies=[Depends(require_admin_or_manager)])
async def upload_archive(
    title: str = Query(..., description="Titre de l'archive"),
    file: UploadFile = File(..., description="Fichier à archiver (image, audio, vidéo, document)"),
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """
    Upload un fichier multimédia dans les archives de l'association.
    Réservé aux admins et managers.

    Types acceptés :
    - Images : JPG, PNG, WebP, GIF
    - Audio : MP3, AAC, OGG, WAV, M4A
    - Vidéo : MP4, WebM, MOV, AVI, WMV
    - Documents : PDF, DOC, DOCX, XLS, XLSX, PPT, PPTX, TXT
    """
    max_mb = MAX_UPLOAD_SIZE // (1024 * 1024)
    file_content = await read_capped(
        file,
        max_bytes=MAX_UPLOAD_SIZE,
        size_error=f"Le fichier ne doit pas dépasser {max_mb} Mo",
    )

    if len(file_content) == 0:
        raise BusinessRuleError("Le fichier est vide")

    content_type = file.content_type or "application/octet-stream"
    filename = file.filename or "archive"

    # Signature du fichier VS content-type annoncé : empêche l'upload d'un
    # exécutable renommé en « .png » ou d'un ZIP maquillé en « audio/mpeg ».
    verify_magic_bytes(file_content, content_type)

    service = ArchiveService(db)
    archive = await service.upload_archive(
        title=title,
        file_content=file_content,
        content_type=content_type,
        filename=filename,
        uploaded_by=current_member,
    )
    await db.commit()

    return success_response(
        data=archive.model_dump(),
        message=f"Archive '{archive.title}' uploadée avec succès",
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /archives/{id} — Détail d'une archive
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/{archive_id}")
async def get_archive(
    archive_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    service = ArchiveService(db)
    archive = await service.get_archive(archive_id)

    return success_response(
        data=archive.model_dump(),
        message=f"Archive '{archive.title}'",
    )


# ─────────────────────────────────────────────────────────────────────────────
# PATCH /archives/{id} — Modifier les métadonnées
# ─────────────────────────────────────────────────────────────────────────────


@router.patch("/{archive_id}", dependencies=[Depends(require_admin_or_manager)])
async def update_archive(
    archive_id: str,
    data: UpdateArchiveRequest,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Met à jour le titre et/ou la description d'une archive."""
    service = ArchiveService(db)
    archive = await service.update_archive(archive_id, data)
    await db.commit()

    return success_response(
        data=archive.model_dump(),
        message=f"Archive '{archive.title}' mise à jour",
    )


# ─────────────────────────────────────────────────────────────────────────────
# DELETE /archives/{id} — Supprimer une archive
# ─────────────────────────────────────────────────────────────────────────────


@router.delete("/{archive_id}", dependencies=[Depends(require_admin)])
async def delete_archive(
    archive_id: str,
    current_member=Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Supprime une archive (fichier R2 + entrée BDD). Réservé aux admins."""
    service = ArchiveService(db)
    await service.delete_archive(archive_id)
    await db.commit()

    return success_response(
        data=None,
        message="Archive supprimée avec succès",
    )
