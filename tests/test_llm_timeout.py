"""A slow model must not surface as a bare 'ReadTimeout: ' blaming the key; auto mode must move on."""
import httpx
import pytest

from bitunix_agent.agent.core import _llm_error_text
from bitunix_agent.agent.llm import LLM


def _ok(model):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": f"hi from {model}"}}]})


@pytest.mark.asyncio
async def test_timeout_is_retried_then_reported_clearly(monkeypatch):
    calls = []

    async def post(self, url, headers=None, json=None):
        calls.append(json["model"])
        raise httpx.ReadTimeout("")
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setenv("LLM_TIMEOUT", "42")
    llm = LLM("custom", "k", "m1", base_url="http://x/v1")
    assert llm.timeout.read == 42
    with pytest.raises(RuntimeError) as ei:
        await llm.chat("sys", [{"role": "user", "content": "hi"}], [])
    assert len(calls) == 2 and "LLM timeout" in str(ei.value)
    text = _llm_error_text(ei.value)
    assert "took too long" in text and "LLM_TIMEOUT" in text


@pytest.mark.asyncio
async def test_auto_mode_switches_model_on_timeout(monkeypatch):
    async def get(self, url, headers=None):
        return httpx.Response(200, json={"data": [{"id": "slow"}, {"id": "fast"}]})

    async def post(self, url, headers=None, json=None):
        if json["model"] == "slow" and json.get("max_tokens") != 5:   # passes the tiny probe, times out for real
            raise httpx.ReadTimeout("")
        if json["model"] == "auto":
            return httpx.Response(404, text="model_not_found")
        return _ok(json["model"])
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    llm = LLM("custom", "k", "auto", base_url="http://x/v1")
    out = await llm.chat("sys", [{"role": "user", "content": "hi"}], [])
    assert out["content"] == "hi from fast" and llm.model == "fast"


@pytest.mark.asyncio
async def test_base_url_without_v1_is_repaired(monkeypatch):
    seen = []

    async def post(self, url, headers=None, json=None):
        seen.append(url)
        if "/v1/" not in url:
            return httpx.Response(404, text="404 page not found")
        return _ok(json["model"])
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    llm = LLM("custom", "k", "m1", base_url="http://x")
    out = await llm.chat("sys", [{"role": "user", "content": "hi"}], [])
    assert out["content"] == "hi from m1" and llm.base_url == "http://x/v1"
    assert seen == ["http://x/chat/completions", "http://x/v1/chat/completions"]


def test_plain_404_message_points_at_base_url():
    assert "LLM_BASE_URL" in _llm_error_text(RuntimeError("LLM HTTP 404: 404 page not found"))
