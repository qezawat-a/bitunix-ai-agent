"""Tool calls from one model turn: mutating calls run one at a time in order, reads stay parallel."""
import asyncio

import pytest

from bitunix_agent.agent.core import _run_tool_calls


class FakeExecutor:
    def __init__(self, mutating=()):
        self.mutating = set(mutating)
        self.events = []
        self.running = 0
        self.max_running = 0

    def is_mutating(self, name):
        return name in self.mutating

    async def execute(self, name, args, ctx):
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.events.append(("start", name))
        await asyncio.sleep(0.01)
        self.events.append(("end", name))
        self.running -= 1
        return name


def calls(*names):
    return [{"name": n, "arguments": {}} for n in names]


@pytest.mark.asyncio
async def test_mutating_calls_run_sequentially_in_model_order():
    ex = FakeExecutor({"open_position", "set_tpsl"})
    results = await _run_tool_calls(ex, calls("open_position", "set_tpsl"), None)
    assert results == ["open_position", "set_tpsl"]
    assert ex.max_running == 1
    assert ex.events == [("start", "open_position"), ("end", "open_position"),
                         ("start", "set_tpsl"), ("end", "set_tpsl")]


@pytest.mark.asyncio
async def test_read_only_calls_still_run_together():
    ex = FakeExecutor()
    results = await _run_tool_calls(ex, calls("market_snapshot", "account_overview"), None)
    assert results == ["market_snapshot", "account_overview"]
    assert ex.max_running == 2


@pytest.mark.asyncio
async def test_one_mutating_call_makes_the_whole_turn_sequential():
    ex = FakeExecutor({"open_position"})
    await _run_tool_calls(ex, calls("market_snapshot", "open_position"), None)
    assert ex.max_running == 1
    assert [e[1] for e in ex.events if e[0] == "start"] == ["market_snapshot", "open_position"]
