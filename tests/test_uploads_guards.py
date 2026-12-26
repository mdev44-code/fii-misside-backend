"""Garde-fous d'upload : taille streaming et signature de fichier.

On couvre :

1. ``read_capped`` refuse un fichier au-delà de la limite SANS avoir
   agrégé toute sa charge utile en mémoire.
2. Un fichier pile à la limite est accepté.
3. ``verify_magic_bytes`` refuse un fichier dont le contenu ne colle
   pas au MIME annoncé (ex. ``image/png`` avec un contenu PDF).
4. ``verify_magic_bytes`` accepte un contenu conforme.
5. Pour WebP, les octets 8-12 doivent valoir « WEBP » — un WAV
   maquillé en WebP est refusé.
"""

from __future__ import annotations

import io

import pytest

from app.infrastructure.storage.uploads import read_capped, verify_magic_bytes
from app.shared.exceptions import BusinessRuleError


class _StreamingUpload:
    """Minimal remplaçant de ``UploadFile`` pour tester ``read_capped``.

    Ne matérialise JAMAIS tout le contenu en RAM — on passe un
    ``BytesIO`` et chaque appel à ``read`` prend au plus ``n`` octets.
    Le compteur ``bytes_handed`` sert à prouver que ``read_capped``
    s'arrête avant d'avoir lu tout le corps.
    """

    def __init__(self, data: bytes) -> None:
        self._buffer = io.BytesIO(data)
        self.bytes_handed = 0

    async def read(self, n: int = -1) -> bytes:
        chunk = self._buffer.read(n)
        self.bytes_handed += len(chunk)
        return chunk


# ─────────────────────────────────────────────────────────────────────────────
# read_capped
# ─────────────────────────────────────────────────────────────────────────────


async def test_read_capped_rejects_before_full_read() -> None:
    # 10 Mo de contenu, limite à 1 Mo : on doit lever bien avant d'avoir
    # tout lu. On regarde ``bytes_handed`` pour s'en assurer.
    big = b"\x00" * (10 * 1024 * 1024)
    file = _StreamingUpload(big)

    with pytest.raises(BusinessRuleError):
        await read_capped(file, max_bytes=1024 * 1024, size_error="trop gros")

    # On a lu "le dépassement" + un chunk, pas plus — certainement pas
    # les 10 Mo complets.
    assert file.bytes_handed < len(big)
    assert file.bytes_handed <= 3 * 1024 * 1024


async def test_read_capped_accepts_at_limit() -> None:
    # Pile à la limite : on garde.
    data = b"a" * 1024
    file = _StreamingUpload(data)
    out = await read_capped(file, max_bytes=1024, size_error="trop gros")
    assert out == data


async def test_read_capped_accepts_below_limit() -> None:
    file = _StreamingUpload(b"hello")
    out = await read_capped(file, max_bytes=1024, size_error="trop gros")
    assert out == b"hello"


# ─────────────────────────────────────────────────────────────────────────────
# verify_magic_bytes
# ─────────────────────────────────────────────────────────────────────────────


def test_magic_bytes_rejects_fake_png() -> None:
    # Un PDF renommé en « image/png » : la signature ne commence pas
    # par les 8 octets PNG, donc on refuse.
    pdf_like = b"%PDF-1.7\n%..."
    with pytest.raises(BusinessRuleError):
        verify_magic_bytes(pdf_like, "image/png")


def test_magic_bytes_accepts_real_png() -> None:
    png_header = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    # Pas d'exception = signature acceptée.
    verify_magic_bytes(png_header, "image/png")


def test_magic_bytes_accepts_real_jpeg() -> None:
    jpg_header = b"\xff\xd8\xff" + b"\xe0" + b"0" * 32
    verify_magic_bytes(jpg_header, "image/jpeg")


def test_magic_bytes_rejects_wav_masquerading_as_webp() -> None:
    # Un WAV commence par « RIFF....WAVE », un WebP par « RIFF....WEBP ».
    # Le premier doit être refusé quand on l'annonce « image/webp ».
    fake_webp = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"0" * 32
    with pytest.raises(BusinessRuleError):
        verify_magic_bytes(fake_webp, "image/webp")


def test_magic_bytes_accepts_real_webp() -> None:
    real_webp = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"0" * 32
    verify_magic_bytes(real_webp, "image/webp")


def test_magic_bytes_accepts_signatureless_types() -> None:
    # text/plain n'a pas de signature stable : on laisse passer, la
    # protection s'arrête à la liste blanche des content-types et à
    # l'extension.
    verify_magic_bytes(b"Hello, world.", "text/plain")
