import pytest
from bitunix_agent.agent.core import _is_content_filter


def test_content_filter_detected():
    e = RuntimeError('LLM HTTP 400: {"error":{"type":"content_filter_error","code":"content_filter"}}')
    assert _is_content_filter(e)
    assert _is_content_filter(RuntimeError("LLM HTTP 400: data_inspection_failed"))
    assert not _is_content_filter(RuntimeError("LLM HTTP 401: invalid api key"))


def test_slack_helpers():
    pytest.importorskip("slack_bolt")
    from bitunix_agent.interfaces.slack_bot import _asks_for_id, to_slack_markdown
    assert _asks_for_id("I need my member id")
    assert _asks_for_id("id")
    assert _asks_for_id("whoami")
    assert not _asks_for_id("analyze BTCUSDT")
    assert to_slack_markdown("**Bold** text\n## Head") == "*Bold* text\n*Head*"


def test_toobit_proxy_on_own_port_is_ignored(monkeypatch):
    from bitunix_agent.config import _proxy_setting
    monkeypatch.setenv("TOOBIT_PROXY", "http://127.0.0.1:8080")
    monkeypatch.delenv("API_PORT", raising=False)
    assert _proxy_setting() is None
    monkeypatch.setenv("TOOBIT_PROXY", "127.0.0.1:10809")
    assert _proxy_setting() == "http://127.0.0.1:10809"
    monkeypatch.setenv("TOOBIT_PROXY", "direct")
    assert _proxy_setting() == "direct"


@pytest.mark.asyncio
async def test_rest_region_block_message():
    import httpx
    from bitunix_agent.exchange.toobit import ToobitREST
    from bitunix_agent.exchange.errors import ExchangeAPIError
    c = ToobitREST(transport=httpx.MockTransport(lambda r: httpx.Response(403, text="<html>blocked</html>")))
    with pytest.raises(ExchangeAPIError) as ei:
        await c.call("get_tickers", {"symbols": "BTCUSDT"})
    assert "region" in str(ei.value)
    await c.close()


def test_quiet_tasks():
    from bitunix_agent.engine.monitor import _is_quiet
    assert _is_quiet("SILENT", None)
    assert _is_quiet("REST down. Price 0.1335 +57%", "REST down. Price 0.1401 +61%")
    assert not _is_quiet("LONG signal on INITUSDT, order placed", "REST down. Price 0.1335")
    assert not _is_quiet("REST down", None)
