"""Suppression R2/S3 : résolution de la clé et journalisation.

On vérifie :

1. ``_extract_s3_key`` retrouve la clé dans l'URL
   ``https://<bucket>.s3.<region>.amazonaws.com/<key>`` (format AWS).
2. Il la retrouve dans un endpoint R2 ``<endpoint>/<bucket>/<key>``.
3. Il la retrouve derrière un **domaine personnalisé**
   ``https://cdn.monasso.sn/<key>`` quand ``AWS_S3_PUBLIC_URL`` est
   configuré — c'est le cas qui causait silencieusement des fichiers
   orphelins sur R2.
4. ``delete_profile_picture`` et ``delete_archive`` journalisent un
   échec (``ClientError`` de boto) au lieu de le gober silencieusement.
"""

from __future__ import annotations

import logging

import pytest
from botocore.exceptions import ClientError

from app.infrastructure.storage import s3 as s3_module


@pytest.fixture
def configured_bucket(monkeypatch):
    """Fixture générique : fixe bucket, région, endpoint, public URL."""
    monkeypatch.setattr(s3_module.settings, "aws_s3_bucket_name", "fii-bucket")
    monkeypatch.setattr(s3_module.settings, "aws_s3_region", "auto")
    monkeypatch.setattr(
        s3_module.settings, "aws_s3_endpoint_url", "https://r2.example.com"
    )
    monkeypatch.setattr(s3_module.settings, "aws_s3_public_url", None)


# ─────────────────────────────────────────────────────────────────────────────
# 1 — URL AWS classique
# ─────────────────────────────────────────────────────────────────────────────


def test_extracts_key_from_aws_style_url(configured_bucket) -> None:
    url = "https://fii-bucket.s3.us-east-1.amazonaws.com/profiles/abc/xyz.png"
    assert s3_module._extract_s3_key(url) == "profiles/abc/xyz.png"


# ─────────────────────────────────────────────────────────────────────────────
# 2 — URL R2 avec endpoint custom
# ─────────────────────────────────────────────────────────────────────────────


def test_extracts_key_from_endpoint_style_url(configured_bucket) -> None:
    url = "https://r2.example.com/fii-bucket/archives/image/1234.jpg"
    assert s3_module._extract_s3_key(url) == "archives/image/1234.jpg"


# ─────────────────────────────────────────────────────────────────────────────
# 3 — domaine personnalisé (le bucket n'apparaît NULLE PART dans l'URL)
# ─────────────────────────────────────────────────────────────────────────────


def test_extracts_key_from_custom_public_domain(monkeypatch) -> None:
    monkeypatch.setattr(s3_module.settings, "aws_s3_bucket_name", "fii-bucket")
    monkeypatch.setattr(
        s3_module.settings, "aws_s3_endpoint_url", "https://r2.example.com"
    )
    monkeypatch.setattr(
        s3_module.settings, "aws_s3_public_url", "https://cdn.monasso.sn"
    )

    url = "https://cdn.monasso.sn/profiles/abc/xyz.png"
    assert s3_module._extract_s3_key(url) == "profiles/abc/xyz.png"


def test_custom_public_domain_with_trailing_slash(monkeypatch) -> None:
    monkeypatch.setattr(s3_module.settings, "aws_s3_bucket_name", "fii-bucket")
    monkeypatch.setattr(
        s3_module.settings, "aws_s3_public_url", "https://cdn.monasso.sn/"
    )
    url = "https://cdn.monasso.sn/archives/video/1.mp4"
    assert s3_module._extract_s3_key(url) == "archives/video/1.mp4"


# ─────────────────────────────────────────────────────────────────────────────
# 4 — échec de suppression → journalisé (pas de silence)
# ─────────────────────────────────────────────────────────────────────────────


class _BoomClient:
    """Faux client S3 dont le ``delete_object`` lève un ClientError."""

    def delete_object(self, *, Bucket, Key):  # noqa: N803 - signature boto
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "nope"}},
            "DeleteObject",
        )


async def test_delete_profile_picture_logs_failure(
    configured_bucket, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(s3_module, "_get_s3_client", lambda: _BoomClient())

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.storage.s3"):
        await s3_module.delete_profile_picture(
            "https://fii-bucket.s3.auto.amazonaws.com/profiles/abc/x.png"
        )

    assert any(
        "delete_profile_picture" in rec.message
        and "AccessDenied" in rec.message
        for rec in caplog.records
    )


async def test_delete_archive_logs_failure(
    configured_bucket, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(s3_module, "_get_s3_client", lambda: _BoomClient())

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.storage.s3"):
        await s3_module.delete_archive(
            "https://r2.example.com/fii-bucket/archives/image/1.jpg"
        )

    assert any(
        "delete_archive" in rec.message and "AccessDenied" in rec.message
        for rec in caplog.records
    )


async def test_delete_archive_logs_when_key_cannot_be_resolved(
    configured_bucket, monkeypatch, caplog
) -> None:
    """Une URL qui ne colle ni au bucket, ni à l'endpoint, ni au CDN :
    on ne supprime rien mais on avertit, pour qu'un admin voit que
    l'objet reste orphelin côté R2."""

    monkeypatch.setattr(s3_module.settings, "aws_s3_bucket_name", "other-bucket")
    monkeypatch.setattr(s3_module.settings, "aws_s3_public_url", None)
    # Pas de boom possible : on vérifie juste le log.
    monkeypatch.setattr(s3_module, "_get_s3_client", lambda: _BoomClient())

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.storage.s3"):
        # Pas de bucket ni d'endpoint connu → clé résolue depuis le path
        # (on tombe sur le chemin « dernier recours »). Pour forcer le
        # log d'absence de clé, on passe une URL sans path.
        await s3_module.delete_archive("https://orphan.example.com")

    assert any("clé introuvable" in rec.message for rec in caplog.records)
