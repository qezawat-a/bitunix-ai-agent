"""Toobit client: signing, symbol mapping, order parameters, positions parsing, TP/SL, transport. All HTTP is mocked."""
from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from bitunix_agent.exchange.errors import BitunixAPIError, ValidationError
from bitunix_agent.exchange.toobit import ToobitREST, ToobitWS, from_toobit, to_toobit
from bitunix_agent.exchange.toobit.rest import ToobitAPIError, _parse_pid
from bitunix_agent.exchange.toobit.signing import build_query, sign

KEY, SECRET = "test-key", "test-secret"

BTC = {"symbol": "BTC-SWAP-USDT", "status": "TRADING", "inverse": False, "contractMultiplier": "0.001", "minTradePrecision": "0.1",
       "underlying": "BTC", "marginToken": "USDT", "indexToken": "BTCUSDT", "quoteAssetPrecision": "0.1",
       "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                   {"filterType": "LOT_SIZE", "minQty": "0.0001", "maxQty": "120", "stepSize": "0.0001"},
                   {"filterType": "LIMIT_TRADING", "buyPriceUpRate": "0.05", "sellPriceDownRate": "0.05"}],
       "riskLimits": [{"maxLeverage": "200.0"}, {"maxLeverage": "100.0"}]}
DOGE = {**BTC, "symbol": "DOGE-SWAP-USDT", "contractMultiplier": "1", "minTradePrecision": "1", "underlying": "DOGE",
        "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.00001"},
                    {"filterType": "LOT_SIZE", "minQty": "63", "maxQty": "300000000", "stepSize": "1"}]}
EXCHANGE_INFO = {"contracts": [BTC, DOGE, {**BTC, "symbol": "BTC-SWAP", "inverse": True}]}


class Router:
    """Mock Toobit server: routes[(METHOD, path)] = json or callable(request) -> (status, json)."""

    def __init__(self, routes=None):
        self.routes = {("GET", "/api/v1/time"): lambda r: (200, {"serverTime": 1_700_000_000_000}),
                       ("GET", "/api/v1/exchangeInfo"): EXCHANGE_INFO, **(routes or {})}
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        h = self.routes.get((request.method, request.url.path))
        if h is None:
            return httpx.Response(404, json={"code": -1, "msg": f"no mock for {request.method} {request.url.path}"})
        status, body = h(request) if callable(h) else (200, h)
        return httpx.Response(status, json=body)

    def params(self, i: int = -1) -> dict:
        return dict(parse_qsl(urlsplit(str(self.calls[i].url)).query, keep_blank_values=True))

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [c for c in self.calls if c.method == method and c.url.path == path]


def client(router: Router, **kw) -> ToobitREST:
    return ToobitREST(KEY, SECRET, transport=httpx.MockTransport(router), **kw)


def qp(req: httpx.Request) -> dict:
    return dict(parse_qsl(urlsplit(str(req.url)).query, keep_blank_values=True))


# ---------------------------------------------------------------------- signing
def test_signature_matches_openssl_on_official_doc_inputs():
    # Inputs from the docs' "SIGNED Endpoint Examples". The digest printed in the docs (8420e499...) does not reproduce with
    # its own openssl command; the expected value below is `echo -n "<query>" | openssl dgst -sha256 -hmac "<secret>"`.
    secret = "30lfjDT51iOG1kYZnDoLNynOyMdIcmQyO1XYfxzYOmQfx9tjiI98Pzio4uhZ0Uk2"
    q = build_query({"symbol": "BTC-SWAP-USDT", "side": "SELL", "type": "LIMIT", "timeInForce": "GTC", "quantity": 1,
                     "price": 400, "recvWindow": 100000, "timestamp": 1668481902307})
    assert q == "symbol=BTC-SWAP-USDT&side=SELL&type=LIMIT&timeInForce=GTC&quantity=1&price=400&recvWindow=100000&timestamp=1668481902307"
    assert sign(secret, q) == "c51bc80daaf1608a3ab11bec7e3b35a41d351e0224f46b0326447c489d790034"


def test_signature_mixed_query_and_body_has_no_ampersand_between():
    secret = "30lfjDT51iOG1kYZnDoLNynOyMdIcmQyO1XYfxzYOmQfx9tjiI98Pzio4uhZ0Uk2"
    assert sign(secret, "symbol=BTC-SWAP-USDT&side=SELL&type=LIMIT&timeInForce=GTC",
                "quantity=1&price=400&recvWindow=10000000&timestamp=1668481902307") == \
        "7abb3b48084b204592d0d6d6a620a77d210a101afd8d4786446b27ac9d4c9d45"


async def test_signed_request_on_the_wire():
    r = Router({("GET", "/api/v1/futures/balance"): [{"coin": "USDT", "balance": "100", "availableBalance": "80",
                                                       "positionMargin": "15", "orderMargin": "5", "crossUnRealizedPnl": "1.5"}]})
    c = client(r, recv_window=4000)
    acct = await c.get_single_account()
    req = r.find("GET", "/api/v1/futures/balance")[0]
    raw_q = urlsplit(str(req.url)).query
    body, sig = raw_q.rsplit("&signature=", 1)
    assert sig == hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    assert req.headers["X-BB-APIKEY"] == KEY
    p = qp(req)
    assert p["recvWindow"] == "4000" and p["timestamp"].isdigit()
    assert r.find("GET", "/api/v1/time"), "clock is synced before the first signed call"
    assert acct == {**acct, "available": "80", "margin": "15", "frozen": "5", "crossUnrealizedPNL": "1.5", "positionMode": "HEDGE"}
    await c.close()


async def test_batch_json_body_is_signed_after_the_query():
    r = Router({("POST", "/api/v1/futures/batchOrders"): {"code": 200, "result": [{"code": 200, "order": {"orderId": "1", "clientOrderId": "a"}}]}})
    c = client(r)
    res = await c.batch_order("BTCUSDT", [{"qty": "0.01", "price": "50000", "side": "BUY", "tradeSide": "OPEN", "orderType": "LIMIT",
                                           "effect": "GTC", "clientId": "a"}])
    req = r.find("POST", "/api/v1/futures/batchOrders")[0]
    q, sig = urlsplit(str(req.url)).query.rsplit("&signature=", 1)
    assert sig == hmac.new(SECRET.encode(), (q + req.content.decode()).encode(), hashlib.sha256).hexdigest()
    items = json.loads(req.content)
    assert items[0]["symbol"] == "BTC-SWAP-USDT" and items[0]["quantity"] == "10" and items[0]["side"] == "BUY_OPEN"
    assert res["successList"] == [{"orderId": "1", "clientId": "a"}]
    await c.close()


# ---------------------------------------------------------------------- symbols
@pytest.mark.parametrize("given,expected", [("BTCUSDT", "BTC-SWAP-USDT"), ("btc", "BTC-SWAP-USDT"), ("BTC/USDT", "BTC-SWAP-USDT"),
                                            ("BTC-SWAP-USDT", "BTC-SWAP-USDT"), ("btcswapusdt", "BTC-SWAP-USDT"),
                                            ("1000PEPEUSDT", "1000PEPE-SWAP-USDT"), ("ETHUSDT.P".replace(".P", ""), "ETH-SWAP-USDT")])
def test_to_toobit(given, expected):
    assert to_toobit(given) == expected
    assert from_toobit(expected) == expected.replace("-SWAP-", "")


def test_only_usdt_margined():
    with pytest.raises(ValueError):
        to_toobit("BTC-SWAP-USDC")
    with pytest.raises(ValueError):
        to_toobit("BTCUSDC")


def test_position_id_roundtrip():
    assert _parse_pid("BTCUSDT:LONG") == ("BTCUSDT", "LONG")
    with pytest.raises(ValidationError):
        _parse_pid("12345")


async def test_trading_pairs_rules_in_base_coin():
    c = client(Router())
    rows = {r["symbol"]: r for r in await c.get_trading_pairs()}
    assert set(rows) == {"BTCUSDT", "DOGEUSDT"}   # inverse BTC-SWAP left out
    btc = rows["BTCUSDT"]
    assert btc["basePrecision"] == 4 and btc["quotePrecision"] == 1 and btc["maxLeverage"] == 200
    assert btc["minTradeVolume"] == "0.0001" and btc["priceProtectScope"] == "0.05" and btc["symbolStatus"] == "OPEN"
    assert rows["DOGEUSDT"]["basePrecision"] == 0
    await c.close()


# ---------------------------------------------------------------------- order parameters
async def test_market_long_open_params():
    c = client(Router())
    p = await c.order_params(symbol="BTCUSDT", qty="0.0123", side="BUY", tradeSide="OPEN", orderType="MARKET", clientId="cid1")
    assert p == {"symbol": "BTC-SWAP-USDT", "side": "BUY_OPEN", "type": "LIMIT", "quantity": "12.3", "priceType": "MARKET",
                 "newClientOrderId": "cid1"}
    await c.close()


async def test_limit_short_with_tpsl_and_trigger_mapping():
    c = client(Router())
    p = await c.order_params(symbol="BTCUSDT", qty=Decimal("0.5"), side="SELL", tradeSide="OPEN", orderType="LIMIT", price="60000.5",
                             effect="POST_ONLY", tpPrice="55000", tpStopType="MARK_PRICE", slPrice="62000")
    assert p["side"] == "SELL_OPEN" and p["priceType"] == "INPUT" and p["price"] == "60000.5" and p["timeInForce"] == "POST_ONLY"
    assert p["quantity"] == "500"
    assert p["takeProfit"] == "55000" and p["tpTriggerBy"] == "MARK_PRICE"
    assert p["stopLoss"] == "62000" and p["slTriggerBy"] == "CONTRACT_PRICE"   # no stop type given -> default LAST (CONTRACT_PRICE)
    await c.close()


async def test_default_stop_type_is_a_setting():
    c = client(Router(), default_stop_type="MARK_PRICE")
    p = await c.order_params(symbol="BTCUSDT", qty="0.01", side="BUY", slPrice="1")
    assert p["slTriggerBy"] == "MARK_PRICE"
    await c.close()


@pytest.mark.parametrize("side,trade_side,pid,expected", [
    ("BUY", "CLOSE", None, "SELL_CLOSE"),    # Bitunix HEDGE: close long = side BUY + CLOSE -> Toobit SELL_CLOSE
    ("SELL", "CLOSE", None, "BUY_CLOSE"),    # close short
    ("SELL", "CLOSE", "BTCUSDT:LONG", "SELL_CLOSE"),   # positionId wins
    ("BUY", "CLOSE", "BTCUSDT:SHORT", "BUY_CLOSE"),
    ("SELL", "OPEN", None, "SELL_OPEN"), ("BUY", None, None, "BUY_OPEN")])
async def test_hedge_side_mapping(side, trade_side, pid, expected):
    c = client(Router())
    p = await c.order_params(symbol="BTCUSDT", qty="0.01", side=side, tradeSide=trade_side, positionId=pid)
    assert p["side"] == expected
    await c.close()


async def test_qty_is_floored_to_contract_step_and_tiny_qty_rejected():
    c = client(Router())
    assert await c.to_contracts("BTCUSDT", "0.01239") == "12.3"
    assert await c.to_contracts("DOGEUSDT", "881.9") == "881"
    with pytest.raises(ValidationError):
        await c.to_contracts("BTCUSDT", "0.00001")
    await c.close()


async def test_place_order_dry_run_sends_nothing():
    r = Router()
    c = client(r, dry_run=True)
    res = await c.place_order(symbol="BTCUSDT", qty="0.01", side="BUY", tradeSide="OPEN", orderType="MARKET")
    assert res["dry_run"] is True and res["params"]["quantity"] == "10"
    assert not r.find("POST", "/api/v1/futures/order")
    await c.close()


async def test_place_order_live_path():
    r = Router({("POST", "/api/v1/futures/order"): lambda q: (200, {"orderId": "99", "clientOrderId": qp(q)["newClientOrderId"],
                                                                   "status": "NEW"})})
    c = client(r)
    res = await c.place_order(symbol="BTCUSDT", qty="0.002", side="SELL", tradeSide="OPEN", orderType="MARKET")
    assert res["orderId"] == "99" and res["contracts"] == "2" and res["toobitSide"] == "SELL_OPEN"
    await c.close()


# ---------------------------------------------------------------------- positions
POSITIONS = [{"symbol": "BTC-SWAP-USDT", "side": "LONG", "avgPrice": "50000", "position": "20", "available": "20", "leverage": "10",
              "lastPrice": "51000", "positionValue": "1000", "flp": "45500", "margin": "100", "marginRate": "0.1",
              "unrealizedPnL": "20", "profitRate": "0.2", "realizedPnL": "-0.5", "marginType": "ISOLATED", "markPrice": "51000"},
             {"symbol": "BTC-SWAP-USDT", "side": "SHORT", "avgPrice": "52000", "position": "0", "available": "0"},
             {"symbol": "DOGE-SWAP-USDT", "side": "SHORT", "avgPrice": "0.2", "position": "500", "available": "500", "leverage": "5",
              "flp": "0.24", "margin": "20", "unrealizedPnL": "-1", "marginType": "CROSS", "markPrice": "0.202"}]


async def test_positions_parsing():
    c = client(Router({("GET", "/api/v1/futures/positions"): POSITIONS}))
    ps = await c.get_pending_positions()
    assert len(ps) == 2   # empty SHORT dropped
    btc = ps[0]
    assert btc["positionId"] == "BTCUSDT:LONG" and btc["symbol"] == "BTCUSDT" and btc["side"] == "LONG"
    assert btc["qty"] == "0.02" and btc["contracts"] == "20" and btc["entryValue"] == "1000.00"
    assert btc["liqPrice"] == "45500" and btc["unrealizedPNL"] == "20" and btc["margin"] == "100" and btc["marginMode"] == "ISOLATION"
    from bitunix_agent.engine.monitor import position_leverage, position_roi
    from bitunix_agent.engine.trading import pos_is_long
    assert pos_is_long(btc) and not pos_is_long(ps[1])
    assert position_roi(btc) == 20.0 and position_leverage(btc) == 10.0
    one = await c.get_pending_positions(positionId="DOGEUSDT:SHORT")
    assert [p["qty"] for p in one] == ["500"]
    await c.close()


async def test_history_positions_skip_paging_has_no_duplicates():
    rows = [{"id": str(i), "symbol": "BTC-SWAP-USDT", "side": "LONG", "realizedPnL": "1", "realizedPnlWithoutFee": "1.2",
             "openFee": "0.1", "closeFee": "0.1"} for i in range(150)]
    r = Router({("GET", "/api/v1/futures/historyPositions"): lambda q: (200, rows[: int(qp(q)["limit"])])})
    c = client(r)
    p1 = await c.get_history_positions(limit=100, skip=0)
    p2 = await c.get_history_positions(limit=100, skip=100)
    ids = [x["positionId"] for x in p1["positionList"] + p2["positionList"]]
    assert len(ids) == 150 and len(set(ids)) == 150
    assert p1["positionList"][0]["realizedPNL"] == "1.2" and p1["positionList"][0]["fee"] == "0.2"
    await c.close()


# ---------------------------------------------------------------------- TP/SL
def tpsl_orders(sl_qty="0", tp_qty="0"):
    return [{"orderId": "11", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": sl_qty, "type": "STOP_PROFIT_LOSS",
             "side": "SELL_CLOSE", "status": "ORDER_NEW", "stopPrice": "48000", "triggerBy": "CONTRACT_PRICE",
             "orderType": "STOP_LONG_LOSS", "triggerType": 0},
            {"orderId": "12", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": tp_qty, "type": "STOP_PROFIT_LOSS",
             "side": "SELL_CLOSE", "status": "ORDER_NEW", "stopPrice": "56000", "triggerBy": "MARK_PRICE",
             "orderType": "STOP_LONG_PROFIT", "triggerType": 0},
            {"orderId": "13", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": "5", "type": "STOP_PROFIT_LOSS",
             "side": "BUY_CLOSE", "status": "ORDER_NEW", "stopPrice": "60000", "triggerBy": "CONTRACT_PRICE",
             "orderType": "STOP_SHORT_LOSS"}]


async def test_pending_tpsl_parsing():
    r = Router({("GET", "/api/v1/futures/openOrders"): lambda q: (200, tpsl_orders(tp_qty="5"))})
    c = client(r)
    rows = await c.get_pending_tpsl_orders(positionId="BTCUSDT:LONG")
    assert qp(r.find("GET", "/api/v1/futures/openOrders")[0])["type"] == "STOP_PROFIT_LOSS"
    assert [x["id"] for x in rows] == ["11", "12"]   # SHORT leg filtered out
    sl, tp = rows
    assert sl["slPrice"] == "48000" and sl["slStopType"] == "LAST_PRICE" and sl["slQty"] is None and sl["tpPrice"] is None
    assert tp["tpPrice"] == "56000" and tp["tpStopType"] == "MARK_PRICE" and tp["tpQty"] == "0.005"
    assert sl["positionId"] == "BTCUSDT:LONG"
    await c.close()


async def test_position_tpsl_uses_trading_stop_full_position():
    r = Router({("POST", "/api/v1/futures/position/trading-stop"): {}})
    c = client(r)
    await c.place_position_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:SHORT", tpPrice="45000", slPrice="55000.5")
    p = qp(r.find("POST", "/api/v1/futures/position/trading-stop")[0])
    assert p["symbol"] == "BTC-SWAP-USDT" and p["side"] == "SHORT"
    assert p["takeProfit"] == "45000" and p["stopLoss"] == "55000.5"
    assert p["tpTriggerBy"] == p["slTriggerBy"] == "CONTRACT_PRICE"   # LAST price by default
    assert "tpSize" not in p and "slSize" not in p   # full position
    await c.close()


async def test_modify_position_tpsl_amends_existing_sl_and_places_missing_tp():
    only_sl = [o for o in tpsl_orders() if o["orderId"] == "11"]
    r = Router({("GET", "/api/v1/futures/openOrders"): lambda q: (200, only_sl),
                ("POST", "/api/v1/futures/order/update"): {"orderId": "21"},
                ("POST", "/api/v1/futures/position/trading-stop"): {}})
    c = client(r)
    await c.modify_position_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:LONG", slPrice="49500", slStopType="LAST_PRICE",
                                       tpPrice="57000")
    upd = qp(r.find("POST", "/api/v1/futures/order/update")[0])
    assert upd["orderId"] == "11" and upd["type"] == "STOP_PROFIT_LOSS" and upd["stopPrice"] == "49500"
    assert upd["triggerBy"] == "CONTRACT_PRICE"
    ts = qp(r.find("POST", "/api/v1/futures/position/trading-stop")[0])
    assert ts["takeProfit"] == "57000" and "stopLoss" not in ts and ts["side"] == "LONG"
    await c.close()


async def test_partial_tpsl_converts_qty_to_contracts_and_rejects_limit():
    r = Router({("POST", "/api/v1/futures/position/trading-stop"): {}})
    c = client(r)
    await c.place_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:LONG", tpPrice="56000", tpStopType="LAST_PRICE",
                             tpOrderType="MARKET", tpQty="0.005")
    p = qp(r.find("POST", "/api/v1/futures/position/trading-stop")[0])
    assert p["tpSize"] == "5" and p["takeProfit"] == "56000" and p["tpTriggerBy"] == "CONTRACT_PRICE"
    with pytest.raises(ValidationError):
        await c.place_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:LONG", tpPrice="56000", tpOrderType="LIMIT", tpQty="0.005")
    await c.close()


def engine_router():
    return Router({("GET", "/api/v1/futures/positions"): POSITIONS[:1],
                   ("GET", "/api/v1/futures/fundingRate"): [{"symbol": "BTC-SWAP-USDT", "rate": "0.0001", "period": "8H",
                                                             "nextFundingTime": "1"}],
                   ("GET", "/quote/v1/markPrice"): {"symbolId": "BTC-SWAP-USDT", "price": "51000"},
                   ("GET", "/quote/v1/index"): {"index": {"BTCUSDT": "51001"}},
                   ("GET", "/api/v1/futures/openOrders"): lambda q: (200, []),
                   ("POST", "/api/v1/futures/position/trading-stop"): {}})


async def test_engine_set_tpsl_on_toobit_defaults_to_last_price():
    from bitunix_agent.config import Settings
    from bitunix_agent.engine.trading import TradingEngine
    r = engine_router()
    c = client(r)
    eng = TradingEngine(c, None, Settings())
    assert eng.default_stop_type == "LAST_PRICE"
    res = await eng.set_tpsl(symbol="BTCUSDT", stop_loss=48000, take_profit=56000)
    assert res["ok"] and res["method"] == "place_position_tpsl_order"
    p = qp(r.find("POST", "/api/v1/futures/position/trading-stop")[0])
    assert p["slTriggerBy"] == "CONTRACT_PRICE" and p["tpTriggerBy"] == "CONTRACT_PRICE" and p["side"] == "LONG"
    assert (await eng.current_stop("BTCUSDT", "BTCUSDT:LONG", True)) is None
    await c.close()


async def test_engine_tp_ladder_places_partial_rungs_in_contracts():
    from bitunix_agent.config import Settings
    from bitunix_agent.engine.trading import TradingEngine
    r = engine_router()
    c = client(r)
    eng = TradingEngine(c, None, Settings())
    res = await eng.set_tp_ladder(symbol="BTCUSDT", prices=[52000, 53000])
    assert res["ok"], res
    sizes = [qp(x)["tpSize"] for x in r.find("POST", "/api/v1/futures/position/trading-stop")]
    assert sizes == ["10", "10"]   # 0.02 BTC split in two = 10 contracts each
    await c.close()


async def test_engine_close_position_partial_and_full():
    from bitunix_agent.config import Settings
    from bitunix_agent.engine.trading import TradingEngine
    r = engine_router()
    r.routes.update({("POST", "/api/v1/futures/order"): {"orderId": "5"}, ("POST", "/api/v1/futures/flashClose"): {}})
    c = client(r)
    eng = TradingEngine(c, None, Settings())
    res = await eng.close_position(symbol="BTCUSDT", percent=50)
    p = qp(r.find("POST", "/api/v1/futures/order")[0])
    assert res["ok"] and p["side"] == "SELL_CLOSE" and p["quantity"] == "10" and p["priceType"] == "MARKET"
    await eng.close_position(symbol="BTCUSDT")
    f = qp(r.find("POST", "/api/v1/futures/flashClose")[0])
    assert f["symbol"] == "BTC-SWAP-USDT" and f["side"] == "LONG"
    await c.close()


# ---------------------------------------------------------------------- transport errors
async def test_error_payload_becomes_api_error_caught_as_bitunix_error():
    c = client(Router({("GET", "/quote/v1/depth"): lambda q: (400, {"code": -1121, "msg": "Invalid symbol."})}))
    with pytest.raises(BitunixAPIError) as ei:
        await c.get_depth("BTCUSDT", 5)
    assert isinstance(ei.value, ToobitAPIError) and ei.value.code == -1121 and "get_trading_pairs" in ei.value.hint
    await c.close()


async def test_timestamp_error_resyncs_clock_and_retries_once():
    n = {"i": 0}

    def bal(q):
        n["i"] += 1
        return (400, {"code": -1021, "msg": "outside recvWindow"}) if n["i"] == 1 else (200, [{"coin": "USDT", "availableBalance": "1"}])
    r = Router({("GET", "/api/v1/futures/balance"): bal})
    c = client(r)
    acct = await c.get_single_account()
    assert acct["available"] == "1" and len(r.find("GET", "/api/v1/time")) == 2
    await c.close()


async def test_http_429_backs_off_and_retries():
    n = {"i": 0}

    def depth(q):
        n["i"] += 1
        return (429, {"code": -1003, "msg": "Too many requests"}) if n["i"] == 1 else (200, {"b": [["1", "2"]], "a": [["3", "4"]]})
    c = client(Router({("GET", "/quote/v1/depth"): depth}))
    d = await c.get_depth("DOGEUSDT", 5)
    assert d["bids"] == [["1", "2"]] and n["i"] == 2
    await c.close()


async def test_signed_call_without_keys_fails_clearly():
    c = ToobitREST(transport=httpx.MockTransport(Router()))
    with pytest.raises(ToobitAPIError) as ei:
        await c.get_single_account()
    assert ei.value.code == -1107
    await c.close()


async def test_unsupported_api_key_raises_validation():
    c = client(Router())
    with pytest.raises(ValidationError):
        await c.call("get_unknown_thing", {})
    await c.close()


# ---------------------------------------------------------------------- WebSocket normalization
async def test_ws_private_events_normalized():
    c = client(Router())
    await c.contracts()
    ws = ToobitWS(KEY, SECRET, rest=c)
    await ws._dispatch(json.dumps([{"e": "outboundContractPositionInfo", "s": "BTC-SWAP-USDT", "S": "LONG", "p": "50000",
                                    "P": "20", "a": "20", "f": "45000", "m": "100", "r": "0", "up": "3", "v": "10", "mt": "ISOLATED"}]), None)
    evt = ws.events.get_nowait()
    assert evt["kind"] == "position" and evt["data"]["event"] == "OPEN" and evt["data"]["qty"] == "0.020"
    assert ws.positions["BTCUSDT:LONG"]["liqPrice"] == "45000"
    await ws._dispatch(json.dumps([{"e": "contractExecutionReport", "s": "BTC-SWAP-USDT", "c": "x", "C": False, "S": "BUY",
                                    "o": "LIMIT", "q": "20", "p": "0", "X": "FILLED", "i": 7, "z": "20", "Z": "1000"}]), None)
    o = ws.events.get_nowait()["data"]
    assert o["orderStatus"] == "FILLED" and o["qty"] == "0.020" and o["averagePrice"] == "50"
    await ws._dispatch(json.dumps({"eventType": "planExecutionReport", "orderId": "9", "symbolId": "BTC-SWAP-USDT",
                                   "planOrderType": "STOP_LONG_LOSS", "status": "ORDER_FILLED", "triggerPrice": "48000",
                                   "origQty": "0"}), None)
    t = ws.events.get_nowait()["data"]
    assert t["event"] == "CLOSE" and t["positionId"] == "BTCUSDT:LONG" and "SL" in t["meaning"]
    from bitunix_agent.engine.monitor import Monitor
    text = Monitor._format_event(None, {"kind": "tpsl", "data": t})
    assert "BTCUSDT" in text
    await c.close()


async def test_ws_public_mark_price_both_shapes():
    ws = ToobitWS()
    await ws._dispatch(json.dumps({"topic": "markPrice", "data": {"symbolId": "BTC-SWAP-USDT", "price": "51000", "time": 1}}), None)
    await ws._dispatch(json.dumps({"symbol": "ETH-SWAP-USDT", "topic": "markPrice", "data": [{"symbol": "ETH-SWAP-USDT", "markPrice": "3000"}]}), None)
    assert ws.prices["BTCUSDT"]["mp"] == "51000" and ws.prices["ETHUSDT"]["mp"] == "3000"
    with pytest.raises(ValueError):
        await ws.subscribe_kline("BTCUSDT", "1m", "mark")


# ---------------------------------------------------------------------- wiring
def test_exchange_setting_and_factory(monkeypatch):
    from bitunix_agent.config import Settings
    from bitunix_agent.exchange.factory import make_clients
    from bitunix_agent.exchange.rest import BitunixREST
    monkeypatch.delenv("EXCHANGE", raising=False)
    s = Settings()
    assert s.exchange == "bitunix"
    assert isinstance(make_clients(s)[0], BitunixREST)
    monkeypatch.setenv("EXCHANGE", "toobit")
    monkeypatch.setenv("TOOBIT_API_KEY", "k")
    monkeypatch.setenv("TOOBIT_API_SECRET", "s")
    monkeypatch.setenv("TOOBIT_TPSL_STOP_TYPE", "mark_price")
    s = Settings()
    rest, ws = make_clients(s)
    assert s.exchange == "toobit" and s.has_keys and isinstance(rest, ToobitREST) and isinstance(ws, ToobitWS)
    assert rest.default_stop_type == "MARK_PRICE" and ws.rest is rest
    monkeypatch.setenv("EXCHANGE", "kraken")
    assert Settings().exchange == "bitunix"


def test_bitunix_engine_default_stop_type_unchanged():
    from bitunix_agent.config import Settings
    from bitunix_agent.engine.trading import TradingEngine
    from bitunix_agent.exchange.rest import BitunixREST
    assert TradingEngine(BitunixREST(), None, Settings()).default_stop_type == "MARK_PRICE"


def test_toobit_tool_set():
    from bitunix_agent.agent.tools import build_tools
    bt, tb = build_tools(), build_tools("toobit")
    assert "api_place_order" in tb and "api_get_trading_settings" in tb
    assert "Toobit" in tb["api_place_order"].description and "Bitunix" in bt["api_place_order"].description
    assert "3d" not in tb["technical_analysis"].parameters["properties"]["interval"]["enum"]
    assert set(bt) == set(tb)   # same tool names on both exchanges
