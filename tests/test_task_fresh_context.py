import pytest

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings


class SeeLLM:
    model = "see"

    def __init__(self):
        self.seen = []

    async def chat(self, system, messages, tools):
        self.seen.append(list(messages))
        return {"content": "CONFIDENCE 55 WAIT", "tool_calls": [], "raw_assistant": {"role": "assistant", "content": "CONFIDENCE 55 WAIT"}}


@pytest.mark.asyncio
async def test_scheduled_task_does_not_read_old_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    a = Agent(Settings(db_path=str(tmp_path / "agent.db"), llm_api_key="", dry_run=True))
    a.llm = SeeLLM()
    await a.chat("tg:1", "hello")
    for _ in range(3):
        await a.chat("tg:1", "[Scheduled task t1] score EDENUSDT")
    assert all(len(m) == 1 for m in a.llm.seen[1:])          # each run sees only its own prompt
    await a.chat("tg:1", "what did the task say?")
    hist = a.llm.seen[-1]
    assert sum("CONFIDENCE" in (m.get("content") or "") for m in hist if m["role"] == "assistant") == 4   # reports kept (plus the hello reply)
