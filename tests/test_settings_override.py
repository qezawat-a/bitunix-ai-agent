import os

import pytest

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.extensions import store


@pytest.mark.asyncio
async def test_settings_shows_chat_value_hiding_platform_value(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    db = str(tmp_path / "agent.db")
    store.SettingsStore(db).set("RISK_MAX_LEVERAGE", "10")
    monkeypatch.setenv("RISK_MAX_LEVERAGE", "50")          # what Railway says
    store.apply_overrides(db)
    assert os.environ["RISK_MAX_LEVERAGE"] == "10"
    a = Agent(Settings(db_path=db, llm_api_key="", dry_run=True))
    out = await a.chat("t", "settings")
    assert "OVERRIDES Railway" in out and "set RISK_MAX_LEVERAGE=" in out
    store.PLATFORM_ENV.clear()
