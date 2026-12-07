"""Warning when the application runs as root (Docker user switch failed or disabled)."""
import logging
import os

import pytest

from app import main


def test_running_as_root(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    assert main.running_as_root()
    monkeypatch.setattr(os, "geteuid", lambda: 10001, raising=False)
    assert not main.running_as_root()
    monkeypatch.delattr(os, "geteuid", raising=False)      # Windows
    assert not main.running_as_root()


@pytest.mark.asyncio
async def test_settings_page_shows_warning_only_as_root(async_client, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 10001, raising=False)
    assert 'id="root-warning"' not in (await async_client.get("/config/settings")).text
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    r = await async_client.get("/config/settings")
    assert r.status_code == 200 and 'id="root-warning"' in r.text and "APP_RUN_AS_ROOT" in r.text


@pytest.mark.asyncio
async def test_root_logged_at_startup(tmp_config_dir, monkeypatch, caplog):
    from asgi_lifespan import LifespanManager
    monkeypatch.setenv("CONFIG_DIR", str(tmp_config_dir))
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        async with LifespanManager(main.app):
            pass
    assert any("runs as root" in r.getMessage() for r in caplog.records)
