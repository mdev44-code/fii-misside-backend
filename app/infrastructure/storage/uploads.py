"""Garde-fous d'upload : taille et signature de fichier.

Deux soucis à contrer :

1. **Épuisement mémoire** — un ``await file.read()`` sans borne charge en
   RAM la totalité du corps avant qu'on puisse décider s'il dépasse la
   limite. Un attaquant peut ainsi envoyer 10 Go et tuer le worker.
   ``read_capped`` lit par petits morceaux et s'arrête dès que le seuil
   est franchi : au-delà, on renvoie 400 sans avoir alloué tout le corps.

2. **MIME menti** — le navigateur envoie ``Content-Type`` et ``filename``
   depuis le client ; ni l'un ni l'autre n'est fiable. Un ``.exe`` renommé
   ``.png`` passera nos extensions. ``verify_magic_bytes`` compare les
   premiers octets du fichier à une signature connue ; les types sans
   signature stable (``text/plain`` par exemple) sont acceptés par défaut
   et leur protection s'arrête à l'extension.
"""

from __future__ import annotations

from fastapi import UploadFile

from app.shared.exceptions import BusinessRuleError

# Taille lue à chaque itération : 1 Mo. Compromis entre nombre d'allers-retours
# et surcharge mémoire — on ne gardera jamais plus d'un chunk + le buffer
# accumulé (lui-même borné par ``max_bytes``).
_CHUNK_SIZE = 1024 * 1024


async def read_capped(file: UploadFile, max_bytes: int, size_error: str) -> bytes:
    """Lit ``file`` par morceaux et refuse au-delà de ``max_bytes``.

    Avantage sur ``await file.read()`` : on arrête d'allouer de la mémoire
    dès que le seuil est franchi et on rend une erreur 400 sans jamais
    charger le fichier entier. Un envoi de 10 Go ne consomme donc que
    quelques Mo avant d'être repoussé.

    Soulève ``BusinessRuleError(size_error)`` si le fichier dépasse. La
    réserve d'un octet supplémentaire (``max_bytes + 1``) sert à
    distinguer « pile à la limite » (OK) de « au-delà » (refus).
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes doit être strictement positif")

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise BusinessRuleError(size_error)
        chunks.append(chunk)

    return b"".join(chunks)


# Signatures (« magic bytes ») — premiers octets qui identifient un format
# avec une forte probabilité. On ne couvre pas 100 % des formats : pour
# ``text/plain`` il n'y a aucune signature stable, pour les archives Office
# on ne distingue pas un ``.docx`` d'un ``.xlsx`` au niveau de la signature
# (tous deux sont des ZIP). Les types non listés passent sans vérification
# de signature et retombent sur la vérification d'extension.
_MAGIC_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/jpg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),  # suivi de ....WEBP — on vérifie ci-dessous
    "image/gif": (b"GIF87a", b"GIF89a"),
    "audio/mpeg": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    "audio/mp4": (b"\x00\x00\x00", b"ftyp"),
    "audio/ogg": (b"OggS",),
    "audio/wav": (b"RIFF",),
    "audio/aac": (b"\xff\xf1", b"\xff\xf9", b"ADIF"),
    "audio/webm": (b"\x1a\x45\xdf\xa3",),
    "video/mp4": (b"\x00\x00\x00",),
    "video/mpeg": (b"\x00\x00\x01\xb3", b"\x00\x00\x01\xba"),
    "video/webm": (b"\x1a\x45\xdf\xa3",),
    "video/quicktime": (b"\x00\x00\x00",),
    "video/x-msvideo": (b"RIFF",),
    "video/x-ms-wmv": (b"\x30\x26\xb2\x75",),
    "application/pdf": (b"%PDF-",),
    "application/msword": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    "application/vnd.ms-excel": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    "application/vnd.ms-powerpoint": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    # Les formats « x » OpenXML sont des conteneurs ZIP (PK..).
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (b"PK\x03\x04",),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (b"PK\x03\x04",),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (b"PK\x03\x04",),
}

# Types dont on ne tient PAS de signature : on ne les refuse pas sur ce
# critère (la vérif d'extension + content-type blanc-listé reste en place).
_SIGNATURELESS = frozenset({"text/plain"})


def verify_magic_bytes(content: bytes, content_type: str) -> None:
    """Refuse un fichier dont les premiers octets ne collent pas au MIME.

    ``content_type`` a déjà été blanc-listé par l'appelant ; cette
    fonction est la seconde barrière : elle garantit que le contenu
    *correspond* au type annoncé. Pour ``image/webp``, la signature
    ``RIFF`` seule est trop large (WAV et AVI commencent pareil) : on
    vérifie en plus que les octets 8-12 sont ``WEBP``.

    Lève ``BusinessRuleError`` si le contenu ne correspond pas.
    """
    if content_type in _SIGNATURELESS:
        return

    signatures = _MAGIC_SIGNATURES.get(content_type)
    if signatures is None:
        return

    if not any(content.startswith(sig) for sig in signatures):
        raise BusinessRuleError("Le contenu du fichier ne correspond pas au type annoncé.")

    # Garde spéciale WebP : RIFF <size> WEBP — on ne veut pas accepter un
    # WAV ou un AVI envoyés sous le nom « image/webp ».
    if content_type == "image/webp":
        if len(content) < 12 or content[8:12] != b"WEBP":
            raise BusinessRuleError("Le contenu du fichier ne correspond pas au type annoncé.")
