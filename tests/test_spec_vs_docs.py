"""Proves the code matches the official docs: every endpoint, every request parameter, every response field,
every enum, every error code, every WebSocket channel and push field. Re-run after tools/fetch_docs.py."""
import json
import re
from pathlib import Path

import pytest

from bitunix_agent.exchange import constants as C
from bitunix_agent.exchange.errors import ERROR_CODES
from bitunix_agent.exchange.spec_generated import SPEC
from bitunix_agent.exchange.ws_spec import WS_CHANNELS

ROOT = Path(__file__).resolve().parents[1]
TXT = ROOT / "docs_snapshot" / "official_txt"
URLS = (ROOT / "docs_snapshot" / "urls.txt").read_text().split()

# Same mapping as tools/gen_spec.py TYPE_MAP: doc table type -> SPEC type.
DOC_TYPES = {"string": "string", "String": "string", "int": "int", "int32": "int", "int64": "int",
             "boolean": "bool", "bool": "bool", "list": "list", "decimal": "string", "long": "int", "integer": "int"}

# Request params that differ from the doc table by design (each is an override in tools/gen_spec.py):
# - cancel_orders: the table lists orderId/clientId at top level; the API expects them inside orderList items.
# - modify_order: symbol is not in the table, but it is in the official request example.
PARAM_DEVIATIONS = {
    "cancel_orders": {"reparent": {"orderId": "orderList.orderId", "clientId": "orderList.clientId"}},
    "modify_order": {"extra": {"symbol": {"type": "string", "required": False}}},
}

# Enum values exactly as the doc table rows list them (keyed by endpoint key, flat param name).
STOP, OTYPE = ["MARK_PRICE", "LAST_PRICE"], ["LIMIT", "MARKET"]
DOC_ENUMS = {
    ("adjust_position_margin", "side"): ["LONG", "SHORT"],
    ("change_margin_mode", "marginMode"): ["ISOLATION", "CROSS"],
    ("change_position_mode", "positionMode"): ["ONE_WAY", "HEDGE"],
    ("get_kline", "interval"): ["1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M"],
    ("get_kline", "type"): ["LAST_PRICE", "MARK_PRICE"],
    ("get_depth", "limit"): ["1", "5", "15", "50", "max"],
    ("get_pending_orders", "status"): ["NEW", "PART_FILLED"],
    ("get_history_orders", "status"): ["FILLED", "CANCELED", "PART_FILLED_CANCELED", "EXPIRED"],
    ("get_history_orders", "type"): ["LIMIT", "MARKET"],
    ("place_order", "side"): ["BUY", "SELL"],
    ("place_order", "tradeSide"): ["OPEN", "CLOSE"],
    ("place_order", "orderType"): OTYPE,
    ("place_order", "effect"): ["IOC", "FOK", "GTC", "POST_ONLY"],
    ("place_order", "tpStopType"): STOP,
    ("place_order", "tpOrderType"): OTYPE,
    ("place_order", "slStopType"): STOP,
    ("place_order", "slOrderType"): OTYPE,
    ("modify_order", "tpStopType"): STOP,
    ("modify_order", "tpOrderType"): OTYPE,
    ("modify_order", "slStopType"): STOP,
    ("modify_order", "slOrderType"): OTYPE,
    ("place_tpsl_order", "tpStopType"): STOP,
    ("place_tpsl_order", "slStopType"): STOP,
    ("place_tpsl_order", "tpOrderType"): OTYPE,
    ("place_tpsl_order", "slOrderType"): OTYPE,
    ("modify_tpsl_order", "tpStopType"): STOP,
    ("modify_tpsl_order", "slStopType"): STOP,
    ("modify_tpsl_order", "tpOrderType"): OTYPE,
    ("modify_tpsl_order", "slOrderType"): OTYPE,
    ("place_position_tpsl_order", "tpStopType"): STOP,
    ("place_position_tpsl_order", "slStopType"): STOP,
    ("modify_position_tpsl_order", "tpStopType"): STOP,
    ("modify_position_tpsl_order", "slStopType"): STOP,
    ("batch_order", "orderList.side"): ["BUY", "SELL"],
    ("batch_order", "orderList.tradeSide"): ["OPEN", "CLOSE"],
    ("batch_order", "orderList.orderType"): OTYPE,
    ("batch_order", "orderList.effect"): ["IOC", "FOK", "GTC", "POST_ONLY"],
    ("batch_order", "orderList.tpStopType"): STOP,
    ("batch_order", "orderList.tpOrderType"): OTYPE,
    ("batch_order", "orderList.slStopType"): STOP,
    ("batch_order", "orderList.slOrderType"): OTYPE,
}

# Documented deviation: REST get_kline also accepts "3m". The REST table does not list it, but the live
# API serves it (verified 2026-11-28) and the WS kline docs list 3min. Kept at the user's request.
ENUM_DEVIATIONS = {("get_kline", "interval"): ["3m"]}


def tables(stem):
    t = (TXT / f"{stem}.txt").read_text()
    out = []
    for block in t.split("[TABLE]\n")[1:]:
        rows = [r.split(" | ") for r in block.split("\n[/TABLE]")[0].strip().split("\n")]
        out.append(rows)
    return t, out


def flat(params, prefix=""):
    """Top-level params and their children under the dotted name (parent.child)."""
    names = {}
    for p in params:
        names[prefix + p["name"]] = p
        for c in p.get("children", []):
            names[f"{prefix}{p['name']}.{c['name']}"] = c
    return names


def parse_doc_params(tbl):
    """Doc request table -> {flat name: {type, required, description}}, same names as flat()."""
    out, parent = {}, None
    for row in tbl[1:]:
        name = row[0].strip()
        if not name:
            continue
        typ = DOC_TYPES.get(row[1].strip(), row[1].strip()) if len(row) > 1 else ""
        required = row[2].strip().lower() == "true" if len(row) > 2 else False
        desc = " | ".join(row[3:]) if len(row) > 3 else ""
        if name.startswith(">"):
            name = f"{parent}.{name.lstrip('>').strip()}"
        elif typ == "list":
            parent = name
        out[name] = {"type": typ, "required": required, "description": desc}
    return out


REST_STEMS = [u.split("/futures/")[1].replace(".html", "").replace("/", "__") for u in URLS
              if any(x in u for x in ("/tp_sl/", "/account/", "/market/", "/position/", "/trade/"))]


def test_all_rest_doc_pages_are_covered():
    urls = {v["doc_url"] for v in SPEC.values()}
    rest_urls = [u for u in URLS if any(x in u for x in ("/tp_sl/", "/account/", "/market/", "/position/", "/trade/"))]
    assert len(rest_urls) == 35
    assert set(rest_urls) == urls


@pytest.mark.parametrize("stem", REST_STEMS)
def test_endpoint_matches_doc(stem):
    text, tbls = tables(stem)
    ep = next(v for v in SPEC.values() if v["doc_url"].endswith(stem.replace("__", "/") + ".html"))
    m = re.search(r"HTTP Request\s*\u200b?\s*(GET|POST)\s+(\S+?)(?:Request|$)", text)
    assert (ep["method"], ep["path"]) == (m.group(1), m.group(2))
    rl = re.search(r"Rate Limit:\s*(\d+) req/sec/(uid|ip)", text, re.I)
    assert ep["rate_limit"] == {"per_sec": int(rl.group(1)), "scope": rl.group(2).lower()}
    spec_params = flat(ep["params"])
    req_tbl = tbls[0] if "Request Parameters" in text.split("[TABLE]")[0][-120:] else None
    if req_tbl:
        doc_params = parse_doc_params(req_tbl)
        dev = PARAM_DEVIATIONS.get(ep["key"], {})
        for old, new in dev.get("reparent", {}).items():
            doc_params[new] = doc_params.pop(old)
        doc_params.update(dev.get("extra", {}))
        # Exact set equality both ways: no param missing from code, no extra param in code.
        assert set(doc_params) == set(spec_params), \
            f"{stem}: code-only {sorted(set(spec_params) - set(doc_params))}, doc-only {sorted(set(doc_params) - set(spec_params))}"
        for name, sp in spec_params.items():
            dp = doc_params[name]
            assert sp["doc_required"] == dp["required"], f"{stem}.{name}: required flag differs"
            assert sp["type"] == dp["type"], f"{stem}.{name}: type {sp['type']} != doc {dp['type']}"
            for value in sp.get("enum", []):
                if value in ENUM_DEVIATIONS.get((ep["key"], name), []):
                    continue
                assert value in dp["description"], f"{stem}.{name}: enum value {value} is not in the doc row"
    if "Response Parameters" in text:
        doc_resp = {r[0].strip(): DOC_TYPES.get(r[1].strip(), r[1].strip()) if len(r) > 1 else ""
                    for r in tbls[-1][1:] if r and r[0].strip() and r[0].strip() != "N/A"}
        spec_resp = {r["name"]: r["type"] for r in ep["response"]}
        # Exact set equality both ways, plus the documented type of every field.
        assert set(doc_resp) == set(spec_resp), \
            f"{stem}: code-only {sorted(set(spec_resp) - set(doc_resp))}, doc-only {sorted(set(doc_resp) - set(spec_resp))}"
        for name, typ in spec_resp.items():
            assert typ == doc_resp[name], f"{stem}.{name}: response type {typ} != doc {doc_resp[name]}"


def test_enums_match_docs_exactly():
    spec_enums = {(ep["key"], name): p["enum"] for ep in SPEC.values()
                  for name, p in flat(ep["params"]).items() if p.get("enum")}
    assert set(spec_enums) == set(DOC_ENUMS)
    for key, values in spec_enums.items():
        assert len(values) == len(set(values)), f"{key}: duplicate enum value"
        expected = set(DOC_ENUMS[key]) | set(ENUM_DEVIATIONS.get(key, []))
        assert set(values) == expected, f"{key}: enum {values} != docs {DOC_ENUMS[key]} + deviations {ENUM_DEVIATIONS.get(key, [])}"


def test_every_error_code():
    _, tbls = tables("ErrorCode__error_code")
    doc_codes = {int(r[0]): r[1] for r in tbls[0][1:]}
    assert doc_codes == {k: v for k, v in ERROR_CODES.items()}


WS_STEMS = {
    "depth": "websocket__public__depth_channel", "tickers": "websocket__public__Tickers_Channel",
    "ticker": "websocket__public__Ticker_Channel", "price": "websocket__public__MarketPrice_Channel",
    "kline": "websocket__public__kline_channel", "trade": "websocket__public__Trade_Channel",
    "balance": "websocket__private__Balance_Channel", "position": "websocket__private__Position_Channel",
    "order": "websocket__private__Order_Channel", "tpsl": "websocket__private__Tp_Sl_Channel",
}


@pytest.mark.parametrize("name,stem", list(WS_STEMS.items()))
def test_ws_push_fields(name, stem):
    text, tbls = tables(stem)
    push = [t for t in tbls if t[0][0] == "Parameter" and any(r[0].startswith(">") for r in t[1:])]
    fields = {k.split(".")[-1] for k in WS_CHANNELS[name]["push"]}
    for tbl in push:
        for row in tbl[1:]:
            if row[0].startswith(">") and row[0].lstrip("> ") not in ("ch", "symbol"):
                assert row[0].lstrip("> ").strip() in fields, f"{name}: push field {row[0]} missing"


def test_ws_kline_channels_and_limits():
    text, _ = tables("websocket__public__kline_channel")
    listed = re.findall(r"(?:market|mark)_kline_\w+?(?=,|\n| )", text)
    for ch in listed:
        assert ch in C.WS_KLINE_CHANNELS, ch
    assert len(C.WS_KLINE_CHANNELS) == 30
    prep, _ = tables("websocket__prepare__WebSocket")
    assert "300 channel" in prep and C.WS_MAX_CHANNELS_PER_CONNECTION == 300
    assert "5 messages per second" in prep and C.WS_MAX_MESSAGES_PER_SEC == 5
    assert C.WS_PUBLIC_URL in prep and C.WS_PRIVATE_URL in prep


def test_depth_channels():
    text, _ = tables("websocket__public__depth_channel")
    for ch in C.WS_DEPTH_CHANNELS:
        assert ch in text


def test_changelog_respected():
    text, _ = tables("log__change_log")
    assert "startTime is not supported" in text
    assert "startTime" not in flat(SPEC["get_kline"]["params"])
    assert "MARK_PRICE" in next(p for p in SPEC["get_kline"]["params"] if p["name"] == "type")["enum"]
