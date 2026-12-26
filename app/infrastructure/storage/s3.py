import logging
import unicodedata
import uuid
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from app.config import settings
from app.shared.exceptions import BusinessRuleError

logger = logging.getLogger(__name__)

# Extensions d'image autorisées
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
# Taille max : 5 Mo
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024

# Content-types autorisés
ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
}


def _sanitize_metadata(value: str) -> str:
    """Encode les caractères non-ASCII pour les métadonnées S3."""
    normalized = unicodedata.normalize("NFKD", value)
    return normalized.encode("ascii", errors="ignore").decode("ascii")


def _get_s3_client():
    kwargs = {
        "aws_access_key_id": settings.aws_access_key_id,
        "aws_secret_access_key": settings.aws_secret_access_key,
        "region_name": settings.aws_s3_region,
    }
    # Support optionnel d'un endpoint custom (MinIO, LocalStack, etc.)
    if settings.aws_s3_endpoint_url:
        kwargs["endpoint_url"] = settings.aws_s3_endpoint_url

    return boto3.client("s3", **kwargs)


def _validate_image(file_content: bytes, content_type: str, filename: str) -> str:
    if len(file_content) > MAX_FILE_SIZE_BYTES:
        raise BusinessRuleError(
            f"La photo ne doit pas dépasser {MAX_FILE_SIZE_BYTES // (1024 * 1024)} Mo"
        )

    if content_type not in ALLOWED_CONTENT_TYPES:
        raise BusinessRuleError("Format d'image non autorisé. Formats acceptés : JPG, PNG, WebP")

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise BusinessRuleError(
            f"Extension de fichier non autorisée. Extensions acceptées : {', '.join(ALLOWED_EXTENSIONS)}"
        )

    return ext


async def upload_profile_picture(
    member_id: str,
    file_content: bytes,
    content_type: str,
    filename: str,
) -> str:
    ext = _validate_image(file_content, content_type, filename)

    # Nom de fichier unique : profiles/member_id/uuid.ext
    # → Évite les conflits et les problèmes de cache navigateur
    s3_key = f"profiles/{member_id}/{uuid.uuid4()}.{ext}"

    try:
        client = _get_s3_client()
        client.put_object(
            Bucket=settings.aws_s3_bucket_name,
            Key=s3_key,
            Body=file_content,
            ContentType=content_type,
            Metadata={
                "member_id": str(member_id),
                "original_filename": _sanitize_metadata(filename),
            },
        )
    except NoCredentialsError:
        raise BusinessRuleError("Configuration AWS manquante. Contactez l'administrateur système.")
    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        raise BusinessRuleError(f"Erreur lors de l'upload de la photo ({error_code}). Réessayez.")

    # Construction de l'URL publique
    if settings.aws_s3_endpoint_url:
        public_base = (
            settings.aws_s3_public_url
            or f"{settings.aws_s3_endpoint_url}/{settings.aws_s3_bucket_name}"
        )
        url = f"{public_base}/{s3_key}"
    else:
        url = f"https://{settings.aws_s3_bucket_name}.s3.{settings.aws_s3_region}.amazonaws.com/{s3_key}"

    return url


def _extract_s3_key(url: str) -> str | None:
    """Retrouve la clé S3 d'un objet à partir de son URL publique.

    Trois cas de figure :

    1. URL AWS standard ``https://<bucket>.s3.<region>.amazonaws.com/<key>``
       — on retire le préfixe ``<bucket>/``.
    2. Endpoint R2 ou MinIO ``<endpoint>/<bucket>/<key>`` — même logique.
    3. **Domaine personnalisé** (ex. ``https://cdn.monasso.sn/<key>``) : le
       nom du bucket n'apparaît NULLE PART dans l'URL. On tombe dans ce
       cas quand ``AWS_S3_PUBLIC_URL`` est configuré sur un CNAME : la
       clé est alors toute la portion ``path`` de l'URL. C'est le bug
       qui laissait des fichiers orphelins sur R2.

    Retourne ``None`` si on n'arrive pas à isoler une clé (URL vide,
    mal formée, ou pointant vers un autre bucket qu'on ne connaît pas).
    """
    if not url:
        return None

    bucket = settings.aws_s3_bucket_name
    public_url = settings.aws_s3_public_url

    # Cas 3 d'abord : si un AWS_S3_PUBLIC_URL est configuré et que l'URL
    # commence par lui, la clé est le chemin résiduel. Ça couvre le cas
    # du domaine personnalisé où le bucket n'apparaît pas dans l'URL.
    if public_url:
        base = public_url.rstrip("/")
        if url.startswith(base + "/"):
            return url[len(base) + 1 :].lstrip("/") or None

    # Cas 1 et 2 : le bucket apparaît dans l'URL — on isole ce qui suit.
    if bucket and f"/{bucket}/" in url:
        return url.split(f"/{bucket}/", 1)[1] or None
    if bucket and url.startswith(f"{bucket}/"):
        return url[len(bucket) + 1 :] or None

    # Dernier recours : si tout le reste a échoué et que l'URL semble
    # pointer vers notre propre endpoint, on prend le chemin tel quel.
    parsed = urlparse(url)
    if parsed.path:
        return parsed.path.lstrip("/") or None

    return None


async def delete_profile_picture(url: str) -> None:
    """Supprime un avatar sur S3/R2. Journalise si la suppression échoue.

    On ne lève plus silencieusement : un fichier orphelin reste visible
    des admins dans les logs, ce qui permet de rejouer ou de nettoyer.
    """
    if not url:
        return

    key = _extract_s3_key(url)
    if not key:
        logger.warning("delete_profile_picture: clé introuvable dans l'URL %s", url)
        return

    try:
        client = _get_s3_client()
        client.delete_object(Bucket=settings.aws_s3_bucket_name, Key=key)
    except (ClientError, NoCredentialsError) as exc:
        logger.warning(
            "delete_profile_picture: suppression impossible (key=%s): %s",
            key,
            exc,
        )
    except Exception as exc:  # pragma: no cover - imprévu réseau
        logger.warning(
            "delete_profile_picture: erreur inattendue (key=%s): %s",
            key,
            exc,
        )


# ─────────────────────────────────────────────────────────────────────────────
# ARCHIVES — Types et limites
# ─────────────────────────────────────────────────────────────────────────────

ARCHIVE_MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 Mo

ARCHIVE_ALLOWED = {
    "image/jpeg": ("image", {"jpg", "jpeg"}),
    "image/jpg": ("image", {"jpg", "jpeg"}),
    "image/png": ("image", {"png"}),
    "image/webp": ("image", {"webp"}),
    "image/gif": ("image", {"gif"}),
    "audio/mpeg": ("audio", {"mp3"}),
    "audio/mp4": ("audio", {"m4a"}),
    "audio/ogg": ("audio", {"ogg", "oga"}),
    "audio/wav": ("audio", {"wav"}),
    "audio/aac": ("audio", {"aac"}),
    "audio/webm": ("audio", {"webm"}),
    "video/mp4": ("video", {"mp4"}),
    "video/mpeg": ("video", {"mpeg", "mpg"}),
    "video/webm": ("video", {"webm"}),
    "video/quicktime": ("video", {"mov"}),
    "video/x-msvideo": ("video", {"avi"}),
    "video/x-ms-wmv": ("video", {"wmv"}),
    "application/pdf": ("document", {"pdf"}),
    "application/msword": ("document", {"doc"}),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        "document",
        {"docx"},
    ),
    "application/vnd.ms-excel": ("document", {"xls"}),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ("document", {"xlsx"}),
    "application/vnd.ms-powerpoint": ("document", {"ppt"}),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
        "document",
        {"pptx"},
    ),
    "text/plain": ("document", {"txt"}),
}


def _validate_archive(
    file_content: bytes,
    content_type: str,
    filename: str,
) -> tuple[str, str]:
    """Valide un fichier archive. Retourne (file_type, extension)."""
    if len(file_content) > ARCHIVE_MAX_FILE_SIZE:
        max_mb = ARCHIVE_MAX_FILE_SIZE // (1024 * 1024)
        raise BusinessRuleError(f"Le fichier ne doit pas dépasser {max_mb} Mo")

    if content_type not in ARCHIVE_ALLOWED:
        raise BusinessRuleError(f"Type de fichier non autorisé : {content_type}.")

    file_type, valid_extensions = ARCHIVE_ALLOWED[content_type]
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in valid_extensions:
        raise BusinessRuleError(
            f"Extension de fichier non autorisée. "
            f"Extensions acceptées : {', '.join(sorted(valid_extensions))}"
        )

    return file_type, ext


async def upload_archive(
    archive_id: str,
    file_content: bytes,
    content_type: str,
    filename: str,
) -> tuple[str, str]:
    """
    Upload un fichier archive vers Cloudflare R2.
    Returns (file_url, file_type).
    """
    file_type, ext = _validate_archive(file_content, content_type, filename)
    s3_key = f"archives/{file_type}/{archive_id}.{ext}"

    try:
        client = _get_s3_client()
        client.put_object(
            Bucket=settings.aws_s3_bucket_name,
            Key=s3_key,
            Body=file_content,
            ContentType=content_type,
            Metadata={
                "archive_id": str(archive_id),
                "original_filename": _sanitize_metadata(filename),
                "file_type": file_type,
            },
        )
    except NoCredentialsError:
        raise BusinessRuleError("Configuration R2 manquante. Contactez l'administrateur système.")
    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        raise BusinessRuleError(f"Erreur lors de l'upload du fichier ({error_code}). Réessayez.")

    if settings.aws_s3_endpoint_url:
        public_base = (
            settings.aws_s3_public_url
            or f"{settings.aws_s3_endpoint_url}/{settings.aws_s3_bucket_name}"
        )
        url = f"{public_base}/{s3_key}"
    else:
        url = (
            f"https://{settings.aws_s3_bucket_name}.s3."
            f"{settings.aws_s3_region}.amazonaws.com/{s3_key}"
        )

    return url, file_type


async def delete_archive(url: str) -> None:
    """Supprime un fichier archive de R2. Journalise si la suppression échoue.

    Même logique de résolution de clé que l'avatar : on sait retrouver
    la clé derrière un endpoint R2 ``<endpoint>/<bucket>/<key>`` comme
    derrière un domaine personnalisé ``<cdn>/<key>``.
    """
    if not url:
        return

    key = _extract_s3_key(url)
    if not key:
        logger.warning("delete_archive: clé introuvable dans l'URL %s", url)
        return

    try:
        client = _get_s3_client()
        client.delete_object(Bucket=settings.aws_s3_bucket_name, Key=key)
    except (ClientError, NoCredentialsError) as exc:
        logger.warning(
            "delete_archive: suppression impossible (key=%s): %s",
            key,
            exc,
        )
    except Exception as exc:  # pragma: no cover - imprévu réseau
        logger.warning(
            "delete_archive: erreur inattendue (key=%s): %s",
            key,
            exc,
        )
