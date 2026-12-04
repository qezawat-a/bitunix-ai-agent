"""Toobit client (API v2 orders/algo orders, v1 where v2 has none): signing, symbol mapping, order parameters, positions,
TP/SL, plan orders, transport. All HTTP is mocked."""
from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from bitunix_agent.exchange.errors import ExchangeAPIError, ValidationError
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

    def __call__(self, request: httpx.Request) -> httpx.Response:  # noqa: D401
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


def v2(data):
    """A v2 success answer."""
    return {"code": 200, "msg": "success", "data": data}


def jbody(req: httpx.Request) -> dict | list:
    return json.loads(req.content)


async def test_batch_json_body_is_signed_after_the_query():
    r = Router({("POST", "/api/v2/futures/batch-orders"): v2([{"code": 200, "order": {"orderId": "1", "clientOrderId": "a"}},
                                                              {"code": -2011, "order": None}])})
    c = client(r)
    res = await c.batch_order("BTCUSDT", [{"qty": "0.01", "price": "50000", "side": "BUY", "tradeSide": "OPEN", "orderType": "LIMIT",
                                           "effect": "GTC", "clientId": "a"},
                                          {"qty": "0.02", "side": "SELL", "tradeSide": "OPEN", "clientId": "b"}])
    req = r.find("POST", "/api/v2/futures/batch-orders")[0]
    q, sig = urlsplit(str(req.url)).query.rsplit("&signature=", 1)
    assert sig == hmac.new(SECRET.encode(), (q + req.content.decode()).encode(), hashlib.sha256).hexdigest()
    assert b"\n" not in req.content and b": " not in req.content and req.headers["Content-Type"] == "application/json"
    assert set(qp(req)) == {"timestamp", "recvWindow", "signature"}   # business fields only in the JSON body
    items = jbody(req)
    assert items[0] == {"symbol": "BTC-SWAP-USDT", "side": "BUY", "positionSide": "LONG", "type": "LIMIT", "quantity": "10",
                        "price": "50000", "timeInForce": "GTC", "newClientOrderId": "a"}
    assert items[1]["side"] == "SELL" and items[1]["positionSide"] == "SHORT" and items[1]["type"] == "MARKET"
    assert res["successList"] == [{"orderId": "1", "clientId": "a"}]
    assert res["failureList"][0]["clientId"] == "b" and res["failureList"][0]["errorCode"] == -2011
    assert res["failureList"][0]["errorMsg"] == "CANCEL_REJECTED"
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
    assert p == {"symbol": "BTC-SWAP-USDT", "side": "BUY", "positionSide": "LONG", "type": "MARKET", "quantity": "12.3",
                 "newClientOrderId": "cid1"}
    await c.close()


async def test_limit_short_with_tpsl_and_trigger_mapping():
    c = client(Router())
    p = await c.order_params(symbol="BTCUSDT", qty=Decimal("0.5"), side="SELL", tradeSide="OPEN", orderType="LIMIT", price="60000.5",
                             effect="POST_ONLY", tpPrice="55000", tpStopType="MARK_PRICE", slPrice="62000")
    assert p["side"] == "SELL" and p["positionSide"] == "SHORT" and p["type"] == "LIMIT" and "priceType" not in p
    assert p["price"] == "60000.5" and p["timeInForce"] == "POST_ONLY"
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
    ("BUY", "CLOSE", None, ("SELL", "LONG")),     # J-Rock HEDGE: close long = side BUY + CLOSE -> v2 SELL + LONG
    ("SELL", "CLOSE", None, ("BUY", "SHORT")),    # close short -> v2 BUY + SHORT
    ("SELL", "CLOSE", "BTCUSDT:LONG", ("SELL", "LONG")),   # positionId wins
    ("BUY", "CLOSE", "BTCUSDT:SHORT", ("BUY", "SHORT")),
    ("SELL", "OPEN", None, ("SELL", "SHORT")), ("BUY", None, None, ("BUY", "LONG"))])
async def test_hedge_side_mapping_v2(side, trade_side, pid, expected):
    c = client(Router())
    p = await c.order_params(symbol="BTCUSDT", qty="0.01", side=side, tradeSide=trade_side, positionId=pid)
    assert (p["side"], p["positionSide"]) == expected
    await c.close()


async def test_closing_order_rejects_attached_tpsl():
    c = client(Router())
    with pytest.raises(ValidationError):
        await c.order_params(symbol="BTCUSDT", qty="0.01", side="BUY", tradeSide="CLOSE", slPrice="1")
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
    assert res["dry_run"] is True and res["body"]["quantity"] == "10" and res["path"] == "/api/v2/futures/order"
    assert not r.find("POST", "/api/v2/futures/order")
    await c.close()


async def test_place_order_live_path_v2_json_body():
    r = Router({("POST", "/api/v2/futures/order"): lambda q: (200, v2({"orderId": "99", "clientOrderId": jbody(q)["newClientOrderId"],
                                                                        "status": "NEW"}))})
    c = client(r)
    res = await c.place_order(symbol="BTCUSDT", qty="0.002", side="SELL", tradeSide="OPEN", orderType="MARKET", slPrice="70000")
    assert res["orderId"] == "99" and res["contracts"] == "2" and res["side"] == "SELL" and res["positionSide"] == "SHORT"
    req = r.find("POST", "/api/v2/futures/order")[0]
    q, sig = urlsplit(str(req.url)).query.rsplit("&signature=", 1)
    assert sig == hmac.new(SECRET.encode(), (q + req.content.decode()).encode(), hashlib.sha256).hexdigest()
    b = jbody(req)
    assert b["stopLoss"] == "70000" and b["slTriggerBy"] == "CONTRACT_PRICE" and b["slOrderType"] == "MARKET"
    await c.close()


async def test_v2_error_inside_http_200_raises():
    r = Router({("POST", "/api/v2/futures/order"): {"code": -1131, "msg": "Balance insufficient"}})
    c = client(r)
    with pytest.raises(ExchangeAPIError) as ei:
        await c.place_order(symbol="BTCUSDT", qty="0.002", side="BUY")
    assert ei.value.code == -1131 and ei.value.official == "INSUFFICIENT_BALANCE" and "balance" in ei.value.hint.lower()
    await c.close()


async def test_change_leverage_v2_sends_string():
    r = Router({("POST", "/api/v2/futures/leverage"): v2({"symbolId": "BTC-SWAP-USDT", "leverage": 20})})
    c = client(r)
    res = await c.change_leverage("BTCUSDT", 20)
    p = qp(r.find("POST", "/api/v2/futures/leverage")[0])
    assert p["symbol"] == "BTC-SWAP-USDT" and p["leverage"] == "20" and res == {"symbolId": "BTC-SWAP-USDT", "leverage": 20}
    await c.close()


V2_ORDER = {"time": "1668418485058", "updateTime": "1668418485058", "orderId": "1289182123551455488", "clientOrderId": "test1115",
            "symbol": "BTC-SWAP-USDT", "price": "19000", "leverage": "2", "origQty": "10", "executedQty": "4", "avgPrice": "0",
            "marginLocked": "9.5", "type": "LIMIT", "side": "SELL", "positionSide": "LONG", "timeInForce": "GTC",
            "status": "PARTIALLY_FILLED", "contractMultiplier": "0.001"}


async def test_open_orders_v2_rows():
    r = Router({("GET", "/api/v2/futures/open-orders"): v2([V2_ORDER])})
    c = client(r)
    res = await c.get_pending_orders(symbol="BTCUSDT")
    o = res["orderList"][0]
    assert qp(r.find("GET", "/api/v2/futures/open-orders")[0])["symbol"] == "BTC-SWAP-USDT"
    assert o["qty"] == "0.01" and o["tradeQty"] == "0.004" and o["side"] == "SELL" and o["positionSide"] == "LONG"
    assert o["tradeSide"] == "CLOSE" and o["status"] == "PART_FILLED" and o["orderType"] == "LIMIT"
    await c.close()


async def test_modify_order_v2_update():
    r = Router({("POST", "/api/v2/futures/order/update"): v2({**V2_ORDER, "price": "19500"})})
    c = client(r)
    res = await c.modify_order(orderId="1289182123551455488", price="19500", qty="0.02", symbol="BTCUSDT")
    p = qp(r.find("POST", "/api/v2/futures/order/update")[0])
    assert p["orderId"] == "1289182123551455488" and p["price"] == "19500" and p["quantity"] == "20" and "type" not in p
    assert res["price"] == "19500"
    await c.close()


async def test_cancel_orders_and_cancel_all_v2():
    r = Router({("DELETE", "/api/v2/futures/order"): v2({**V2_ORDER, "status": "CANCELED"}),
                ("DELETE", "/api/v2/futures/batch-orders"): v2(None),
                ("GET", "/api/v2/futures/open-orders"): v2([V2_ORDER, {**V2_ORDER, "symbol": "DOGE-SWAP-USDT"}])})
    c = client(r)
    res = await c.cancel_orders(orderList=[{"orderId": "1"}, {"clientId": "x"}])
    dels = [qp(x) for x in r.find("DELETE", "/api/v2/futures/order")]
    assert dels[0]["orderId"] == "1" and dels[1]["origClientOrderId"] == "x" and len(res["successList"]) == 2
    one = await c.cancel_all_orders("BTCUSDT")
    assert qp(r.find("DELETE", "/api/v2/futures/batch-orders")[0])["symbol"] == "BTC-SWAP-USDT" and one["result"] is None
    await c.cancel_all_orders()
    assert qp(r.find("DELETE", "/api/v2/futures/batch-orders")[1])["symbol"] == "BTC-SWAP-USDT,DOGE-SWAP-USDT"
    assert "side" not in qp(r.find("DELETE", "/api/v2/futures/batch-orders")[1])
    await c.close()


async def test_order_detail_falls_back_to_algo_order():
    algo = {"orderId": "7", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": "2", "type": "STOP_MARKET", "side": "SELL",
            "positionSide": "LONG", "status": "ORDER_NEW", "stopPrice": "90000", "triggerBy": "CONTRACT_PRICE"}
    r = Router({("GET", "/api/v2/futures/order"): lambda q: (400, {"code": -2013, "msg": "Order does not exist."}),
                ("GET", "/api/v2/futures/algo-order"): v2(algo)})
    c = client(r)
    o = await c.get_order_detail(orderId="7")
    assert o["kind"] == "PLAN" and o["triggerPrice"] == "90000" and o["qty"] == "0.002" and o["tradeSide"] == "CLOSE"
    assert o["stopType"] == "LAST_PRICE" and o["orderType"] == "MARKET"
    await c.close()


async def test_history_trades_v2():
    r = Router({("GET", "/api/v2/futures/user-trades"): v2([{"time": "1", "id": "9", "orderId": "5", "symbol": "BTC-SWAP-USDT",
                                                             "price": "19000", "qty": "1", "commissionAsset": "USDT",
                                                             "commission": "0.01", "side": "BUY", "positionSide": "LONG",
                                                             "realizedPnl": "0", "isMaker": True}])})
    c = client(r)
    t = (await c.get_history_trades(symbol="BTCUSDT"))["tradeList"][0]
    assert t["qty"] == "0.001" and t["tradeSide"] == "OPEN" and t["roleType"] == "MAKER" and t["fee"] == "0.01"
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
    """v2 open-algo-orders rows (stopCategory=STOP_PROFIT_LOSS), per the docs examples."""
    return [{"orderId": "11", "clientOrderId": "c11", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": sl_qty,
             "type": "STOP_PROFIT_LOSS_MARKET", "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW", "stopPrice": "48000",
             "triggerBy": "CONTRACT_PRICE", "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP"},
            {"orderId": "12", "symbol": "BTC-SWAP-USDT", "price": "56500", "origQty": tp_qty, "type": "STOP_PROFIT_LOSS",
             "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW", "stopPrice": "56000", "triggerBy": "MARK_PRICE",
             "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP"},
            {"orderId": "13", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": "5", "type": "STOP_PROFIT_LOSS_MARKET",
             "side": "BUY", "positionSide": "SHORT", "status": "ORDER_NEW", "stopPrice": "60000", "triggerBy": "CONTRACT_PRICE",
             "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP"},
            {"orderId": "14", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": "1", "type": "STOP_PROFIT_LOSS_MARKET",
             "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW", "stopPrice": "0", "triggerBy": "CONTRACT_PRICE",
             "stopOrderType": "STOP_LOSS", "stopType": "TRAILING_STOP", "activePrice": "95000", "fallbackType": "RATE",
             "fallbackQuantity": "0.01", "activeStatus": 0}]


async def test_pending_tpsl_parsing_v2():
    r = Router({("GET", "/api/v2/futures/open-algo-orders"): lambda q: (200, v2(tpsl_orders(tp_qty="5")))})
    c = client(r)
    rows = await c.get_pending_tpsl_orders(positionId="BTCUSDT:LONG")
    q = qp(r.find("GET", "/api/v2/futures/open-algo-orders")[0])
    assert q["stopCategory"] == "STOP_PROFIT_LOSS" and q["symbol"] == "BTC-SWAP-USDT" and q["limit"] == "1000"
    assert [x["id"] for x in rows] == ["11", "12", "14"]   # SHORT leg filtered out
    sl, tp, trail = rows
    assert sl["slPrice"] == "48000" and sl["slStopType"] == "LAST_PRICE" and sl["slQty"] is None and sl["tpPrice"] is None
    assert sl["slOrderType"] == "MARKET" and sl["positionId"] == "BTCUSDT:LONG"
    assert tp["tpPrice"] == "56000" and tp["tpStopType"] == "MARK_PRICE" and tp["tpQty"] == "0.005"
    assert tp["tpOrderType"] == "LIMIT" and tp["tpOrderPrice"] == "56500"
    assert trail["trailing"] and trail["activePrice"] == "95000" and trail["slPrice"] == "0"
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
    r = Router({("GET", "/api/v2/futures/open-algo-orders"): lambda q: (200, v2(only_sl)),
                ("POST", "/api/v2/futures/algo-order/update"): v2({"orderId": "21"}),
                ("POST", "/api/v1/futures/position/trading-stop"): {}})
    c = client(r)
    out = await c.modify_position_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:LONG", slPrice="49500", slStopType="LAST_PRICE",
                                             tpPrice="57000")
    upd = qp(r.find("POST", "/api/v2/futures/algo-order/update")[0])
    assert upd["orderId"] == "11" and upd["type"] == "STOP_PROFIT_LOSS" and upd["stopPrice"] == "49500"
    assert upd["triggerBy"] == "CONTRACT_PRICE" and "quantity" not in upd   # never an implicit 0 (= whole position)
    assert out["sl"] == {"orderId": "21"}   # the update answers with the replacement's NEW orderId
    ts = qp(r.find("POST", "/api/v1/futures/position/trading-stop")[0])
    assert ts["takeProfit"] == "57000" and "stopLoss" not in ts and ts["side"] == "LONG"
    await c.close()


async def test_attached_sl_covering_the_position_is_amended_not_duplicated():
    attached = [{**tpsl_orders()[0], "origQty": "20"}]   # SL attached to the opening order: fixed qty = whole position
    r = Router({("GET", "/api/v2/futures/open-algo-orders"): lambda q: (200, v2(attached)),
                ("GET", "/api/v1/futures/positions"): POSITIONS[:1],
                ("POST", "/api/v2/futures/algo-order/update"): v2({"orderId": "22"}),
                ("POST", "/api/v1/futures/position/trading-stop"): {}})
    c = client(r)
    await c.modify_position_tpsl_order(symbol="BTCUSDT", positionId="BTCUSDT:LONG", slPrice="49000")
    assert qp(r.find("POST", "/api/v2/futures/algo-order/update")[0])["orderId"] == "11"
    assert not r.find("POST", "/api/v1/futures/position/trading-stop")
    await c.close()


async def test_modify_tpsl_order_can_switch_to_limit_on_v2():
    r = Router({("POST", "/api/v2/futures/algo-order/update"): v2({**tpsl_orders()[1], "orderId": "31", "price": "56900"})})
    c = client(r)
    row = await c.modify_tpsl_order(orderId="12", tpPrice="57000", tpOrderType="LIMIT", tpOrderPrice="56900", tpQty="0.003",
                                    symbol="BTCUSDT")
    p = qp(r.find("POST", "/api/v2/futures/algo-order/update")[0])
    assert p == {**p, "type": "STOP_PROFIT_LOSS", "orderId": "12", "executionType": "LIMIT", "price": "56900",
                 "stopPrice": "57000", "triggerBy": "CONTRACT_PRICE", "quantity": "3"}
    assert row["orderId"] == "31" and row["tpOrderPrice"] == "56900"
    with pytest.raises(ValidationError):
        await c.modify_tpsl_order(orderId="12", tpOrderType="LIMIT")   # LIMIT needs its order price
    await c.close()


async def test_cancel_tpsl_and_plan_orders_use_v2_algo_delete():
    r = Router({("DELETE", "/api/v2/futures/algo-order"): v2({"orderId": "12", "status": "ORDER_CANCELED"}),
                ("DELETE", "/api/v2/futures/batch-cancel-algo-orders"): v2(None)})
    c = client(r)
    await c.cancel_tpsl_order("12")
    await c.cancel_plan_order("13")
    assert [qp(x)["orderId"] for x in r.find("DELETE", "/api/v2/futures/algo-order")] == ["12", "13"]
    await c.cancel_all_tpsl_orders("BTCUSDT")
    p = qp(r.find("DELETE", "/api/v2/futures/batch-cancel-algo-orders")[0])
    assert p["symbol"] == "BTC-SWAP-USDT" and p["stopCategory"] == "STOP_PROFIT_LOSS"
    await c.close()


async def test_plan_order_params_v2():
    r = Router({("POST", "/api/v2/futures/algo-order"): lambda q: (200, v2({"orderId": "41", "symbol": "BTC-SWAP-USDT", "price": "0",
                                                                             "origQty": qp(q)["quantity"], "type": "STOP_MARKET",
                                                                             "side": "SELL", "positionSide": "LONG",
                                                                             "status": "ORDER_NEW", "stopPrice": "90000",
                                                                             "triggerBy": "CONTRACT_PRICE"}))})
    c = client(r)
    row = await c.place_plan_order(symbol="BTCUSDT", side="BUY", tradeSide="CLOSE", qty="0.002", triggerPrice="90000")
    p = qp(r.find("POST", "/api/v2/futures/algo-order")[0])
    assert p == {**p, "symbol": "BTC-SWAP-USDT", "side": "SELL", "positionSide": "LONG", "type": "STOP_MARKET", "quantity": "2",
                 "stopPrice": "90000", "triggerBy": "CONTRACT_PRICE"}
    assert p["newClientOrderId"] and "price" not in p
    assert row["orderId"] == "41" and row["kind"] == "PLAN" and row["qty"] == "0.002"
    await c.place_plan_order(symbol="BTCUSDT", side="BUY", qty="0.001", triggerPrice="91000", orderType="LIMIT", price="91100",
                             stopType="MARK_PRICE", slPrice="85000")
    p2 = qp(r.find("POST", "/api/v2/futures/algo-order")[1])
    assert p2["type"] == "STOP" and p2["price"] == "91100" and p2["timeInForce"] == "GTC" and p2["triggerBy"] == "MARK_PRICE"
    assert p2["positionSide"] == "LONG" and p2["side"] == "BUY" and p2["stopLoss"] == "85000"
    with pytest.raises(ValidationError):
        await c.place_plan_order(symbol="BTCUSDT", side="BUY", qty="0.001", triggerPrice="0")
    await c.close()


async def test_history_orders_type_routes_to_algo_history():
    r = Router({("GET", "/api/v2/futures/history-algo-orders"): v2([{**tpsl_orders()[0], "status": "ORDER_FILLED"}]),
                ("GET", "/api/v2/futures/history-orders"): v2([V2_ORDER])})
    c = client(r)
    tp = await c.get_history_orders(type="STOP_PROFIT_LOSS")
    assert qp(r.find("GET", "/api/v2/futures/history-algo-orders")[0])["stopCategory"] == "STOP_PROFIT_LOSS"
    assert tp["orderList"][0]["status"] == "ORDER_FILLED"
    reg = await c.get_history_orders(symbol="BTCUSDT", limit=5000)
    assert qp(r.find("GET", "/api/v2/futures/history-orders")[0])["limit"] == "1000"
    assert reg["orderList"][0]["orderId"] == "1289182123551455488"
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
                   ("GET", "/api/v2/futures/open-algo-orders"): lambda q: (200, v2([])),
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
    r.routes.update({("POST", "/api/v2/futures/order"): v2({"orderId": "5"}), ("POST", "/api/v1/futures/flashClose"): {}})
    c = client(r)
    eng = TradingEngine(c, None, Settings())
    res = await eng.close_position(symbol="BTCUSDT", percent=50)
    p = jbody(r.find("POST", "/api/v2/futures/order")[0])
    assert res["ok"] and p["side"] == "SELL" and p["positionSide"] == "LONG" and p["quantity"] == "10" and p["type"] == "MARKET"
    await eng.close_position(symbol="BTCUSDT")
    f = qp(r.find("POST", "/api/v1/futures/flashClose")[0])
    assert f["symbol"] == "BTC-SWAP-USDT" and f["side"] == "LONG"
    await c.close()


# ---------------------------------------------------------------------- transport errors
async def test_error_payload_becomes_api_error():
    c = client(Router({("GET", "/quote/v1/depth"): lambda q: (400, {"code": -1121, "msg": "Invalid symbol."})}))
    with pytest.raises(ExchangeAPIError) as ei:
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
def test_settings_and_factory_are_toobit_only(monkeypatch):
    from bitunix_agent.config import Settings
    from bitunix_agent.exchange.factory import make_clients
    monkeypatch.setenv("TOOBIT_API_KEY", "k")
    monkeypatch.setenv("TOOBIT_API_SECRET", "s")
    monkeypatch.setenv("TOOBIT_TPSL_STOP_TYPE", "mark_price")
    monkeypatch.setenv("EXCHANGE", "bitunix")   # ignored: there is no exchange switch any more
    s = Settings()
    rest, ws = make_clients(s)
    assert s.exchange == "toobit" and s.has_keys and isinstance(rest, ToobitREST) and isinstance(ws, ToobitWS)
    assert rest.default_stop_type == "MARK_PRICE" and ws.rest is rest
    assert not any(f.startswith("bitunix") for f in vars(s))


def test_tool_spec_matches_client_signatures():
    import inspect
    from bitunix_agent.exchange.toobit.tool_spec import TOOL_SPEC
    assert set(TOOL_SPEC) == set(ToobitREST.SUPPORTED)
    for key, ep in TOOL_SPEC.items():
        sig = inspect.signature(getattr(ToobitREST, key))
        has_kw = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
        for prm in ep["params"]:
            assert has_kw or prm["name"] in sig.parameters, (key, prm["name"])
        for name, prm in sig.parameters.items():   # every required client argument is required in the tool schema
            if name != "self" and prm.default is inspect.Parameter.empty and prm.kind is prm.POSITIONAL_OR_KEYWORD:
                assert any(x["name"] == name and x["required"] for x in ep["params"]), (key, name)
        assert ep["toobit"] and all(("v1 " in t or "v2 " in t or "(none" in t) for t in ep["toobit"])


def test_toobit_tool_set():
    from bitunix_agent.agent.tools import build_tools
    tb = build_tools()
    assert {"api_place_order", "api_get_trading_settings", "api_place_plan_order", "api_cancel_all_tpsl_orders"} <= set(tb)
    assert "/api/v2/futures/order" in tb["api_place_order"].description
    assert "/api/v1/futures/position/trading-stop" in tb["api_place_tpsl_order"].description
    assert "3d" not in tb["technical_analysis"].parameters["properties"]["interval"]["enum"]
    assert all("bitunix" not in t.description.lower() for t in tb.values())
