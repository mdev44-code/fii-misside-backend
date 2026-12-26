"""Origines CORS admises selon l'environnement.

On vérifie que la bascule « production » retire ``http://localhost:4200``
et ``http://127.0.0.1:4200`` du jeu d'origines : en prod, la seule source
d'origines est ``ALLOWED_ORIGINS`` du ``.env``. Sinon un attaquant local
(ou un DNS-rebinding) hérite d'un passe-droit permanent.

Le test réimporte ``app.main`` après monkeypatch pour forcer l'exécution
du code module-level.
"""

from __future__ import annotations

import importlib
import sys

import pytest


def _reload_main_with_env(monkeypatch, *, environment: str, origins: str):
    """Recharge ``app.main`` avec un settings fraîchement patché."""
    from app import config

    # Remplace l'instance partagée + le cache @lru_cache. ``settings`` est
    # un singleton (``get_settings`` mémoïse). On patche les attributs
    # directement : plus simple que de forcer une seconde initialisation.
    monkeypatch.setattr(config.settings, "environment", environment)
    monkeypatch.setattr(config.settings, "allowed_origins", origins)

    sys.modules.pop("app.main", None)
    return importlib.import_module("app.main")


def test_localhost_added_in_development(monkeypatch) -> None:
    main = _reload_main_with_env(
        monkeypatch,
        environment="development",
        origins="https://app.monasso.sn",
    )
    assert "http://localhost:4200" in main._ALLOWED_ORIGINS
    assert "http://127.0.0.1:4200" in main._ALLOWED_ORIGINS
    assert "https://app.monasso.sn" in main._ALLOWED_ORIGINS


def test_localhost_removed_in_production(monkeypatch) -> None:
    main = _reload_main_with_env(
        monkeypatch,
        environment="production",
        origins="https://app.monasso.sn",
    )
    # Les deux localhost hériteraient d'un passe-droit permanent s'ils
    # restaient en prod.
    assert "http://localhost:4200" not in main._ALLOWED_ORIGINS
    assert "http://127.0.0.1:4200" not in main._ALLOWED_ORIGINS
    # L'origine légitime, elle, est bien là.
    assert "https://app.monasso.sn" in main._ALLOWED_ORIGINS


@pytest.fixture(autouse=True)
def _restore_main(monkeypatch):
    """Garantit qu'après chaque test on repart d'un ``app.main`` propre.

    Les tests réimportent le module pour exercer le code module-level ;
    sans ce teardown, l'état serait partagé entre les tests qui viennent
    après dans la même session pytest.
    """
    yield
    sys.modules.pop("app.main", None)
