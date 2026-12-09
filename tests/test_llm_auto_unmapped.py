import asyncio
from bitunix_agent.agent import llm as L


def test_unmapped_provider_400_switches_model(monkeypatch):
    c = L.LLM("custom", "k", "AUTO", base_url="https://x.test/v1")
    picks = iter(["auto", "good-model"])
    calls = []

    async def pick():
        c.model = next(picks)
        return c.model

    async def once(system, messages, tools):
        calls.append(c.model)
        if c.model == "auto":
            raise RuntimeError('LLM HTTP 400: {"error":{"message":"litellm.BadRequestError: Unmapped LLM provider '
                               'for this endpoint. You passed model=aisingapore/SEA-LION-E5-Embedding-600M"}}')
        return {"ok": True}

    monkeypatch.setattr(c, "pick_model", pick)
    monkeypatch.setattr(c, "_openai_once", once)
    assert asyncio.run(c._openai("s", [], [])) == {"ok": True}
    assert calls == ["auto", "good-model"]
    assert c._bad_until.get("auto", 0) > 0


def test_promise_detector():
    from bitunix_agent.agent.core import _promises_action
    assert _promises_action("فهمیدم، منتظر نمی‌مانم. بلافاصله سیستم را فعال می‌کنم")
    assert _promises_action("The user is asking about position. Let me check")
    assert _promises_action("بله، شروع می‌کنم. مرحله ۱: تایید خودکار")
    assert not _promises_action("Balance 1.31 USDT, flat, no signal.")


def test_probe_uses_short_timeout(monkeypatch):
    import httpx
    from bitunix_agent.agent import llm as L
    monkeypatch.setenv("LLM_TIMEOUT", "600")
    seen = []
    real = httpx.AsyncClient

    class C(real):
        def __init__(self, *a, **k):
            seen.append(k.get("timeout"))
            k.pop("trust_env", None)
            super().__init__(*a, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [
                {"message": {"content": None, "tool_calls": [{"id": "1", "type": "function",
                 "function": {"name": "ping", "arguments": "{}"}}]}}]})), **k)
    monkeypatch.setattr(L.httpx, "AsyncClient", C)
    c = L.LLM("custom", "k", "auto", "https://x.test/v1")
    c._probing = True
    asyncio.run(c._post("https://x.test/v1/chat/completions", {}, {"model": "m"}))
    assert seen[-1].read == 25.0
