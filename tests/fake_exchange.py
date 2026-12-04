"""In-memory fake of the Toobit USDT-M futures API (v1 market data / account / positions / trading-stop, v2 orders and
algo orders), shapes taken from the official docs examples and the live public API."""
import json
from urllib.parse import parse_qsl, urlsplit

import httpx

SYMBOL = "BTC-SWAP-USDT"
# 1 contract = 0.0001 BTC, so base-coin rules match the old fixtures: basePrecision 4, quotePrecision 1, max qty 0.5 BTC
CONTRACT = {"symbol": SYMBOL, "status": "TRADING", "inverse": False, "contractMultiplier": "0.0001", "minTradePrecision": "1",
            "underlying": "BTC", "marginToken": "USDT", "indexToken": "BTCUSDT", "quoteAssetPrecision": "0.1",
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "LOT_SIZE", "minQty": "0.0001", "maxQty": "0.5", "stepSize": "0.0001"},
                        {"filterType": "LIMIT_TRADING", "buyPriceUpRate": "0.01", "sellPriceDownRate": "0.01"}],
            "riskLimits": [{"maxLeverage": "200.0"}]}
SIGNED_KEYS = {"timestamp", "recvWindow", "signature"}


def position(side="LONG", btc="0.1", avg="60000", **kw):
    """A Toobit position row (size in contracts: 1 contract = 0.0001 BTC)."""
    n = str(int(round(float(btc) / 0.0001)))
    return {"symbol": SYMBOL, "side": side, "avgPrice": avg, "position": n, "available": n, "leverage": "10", "margin": "60",
            "unrealizedPnL": "0", "marginType": "CROSS", "markPrice": avg, **kw}


class FakeExchange:
    def __init__(self, mark="60000"):
        self.mark = mark
        self.leverage = 10
        self.margin_type = "CROSS"
        self.positions = []     # Toobit position rows (see position())
        self.tpsl = []          # v2 algo TP/SL rows
        self.posted = []        # (path, params) for every POST/DELETE: query (minus signing fields) + JSON body
        self.calls = []

    @staticmethod
    def v2(data):
        return httpx.Response(200, json={"code": 200, "msg": "success", "data": data})

    @staticmethod
    def v1(data):
        return httpx.Response(200, json=data)

    def __call__(self, req: httpx.Request):
        p = req.url.path
        q = {k: v for k, v in parse_qsl(urlsplit(str(req.url)).query, keep_blank_values=True) if k not in SIGNED_KEYS}
        body = json.loads(req.content) if req.content else None
        params = {**q, **(body if isinstance(body, dict) else {})}
        if isinstance(body, list):
            params["items"] = body
        self.calls.append((req.method, p, params))
        if req.method in ("POST", "DELETE"):
            self.posted.append((p, params))
        m = self.mark
        if p == "/api/v1/time":
            return self.v1({"serverTime": 1_700_000_000_000})
        if p == "/api/v1/exchangeInfo":
            return self.v1({"contracts": [CONTRACT]})
        if p == "/quote/v1/contract/ticker/24hr":
            return self.v1([{"s": SYMBOL, "c": m, "o": "59000", "h": "61000", "l": "58000", "v": "10000", "qv": "1",
                             "b": m, "a": m, "t": 1}])
        if p == "/quote/v1/depth":
            return self.v1({"b": [["60000", "20000"]], "a": [["60000.1", "10000"]], "t": 1})
        if p == "/api/v1/futures/fundingRate":
            return self.v1([{"symbol": SYMBOL, "rate": "0.0001", "period": "8H", "nextFundingTime": "1"}])
        if p == "/quote/v1/markPrice":
            return self.v1({"symbolId": SYMBOL, "price": m})
        if p == "/quote/v1/index":
            return self.v1({"index": {"BTCUSDT": m}})
        if p == "/api/v1/futures/riskLimits":
            return self.v1([{"level": 1, "value": "100000", "maintainMargin": "0.003", "initialMargin": "0.005", "maxLeverage": 200}])
        if p == "/api/v1/futures/balance":
            return self.v1([{"coin": "USDT", "balance": "1000", "availableBalance": "1000", "positionMargin": "0", "orderMargin": "0",
                             "crossUnRealizedPnl": "0"}])
        if p == "/api/v1/futures/accountLeverage":
            return self.v1([{"symbol": SYMBOL, "leverage": self.leverage, "marginType": self.margin_type}])
        if p == "/api/v2/futures/leverage":
            self.leverage = int(params["leverage"])
            return self.v2({"symbolId": SYMBOL, "leverage": self.leverage})
        if p == "/api/v1/futures/marginType":
            self.margin_type = params["marginType"]
            return self.v1({"code": 200, "symbolId": SYMBOL, "marginType": self.margin_type})
        if p == "/api/v1/futures/positions":
            return self.v1(self.positions)
        if p == "/api/v2/futures/order" and req.method == "POST":
            return self.v2({"orderId": "o1", "clientOrderId": params.get("newClientOrderId"), "symbol": SYMBOL,
                            "side": params.get("side"), "positionSide": params.get("positionSide"), "type": params.get("type"),
                            "origQty": params.get("quantity"), "status": "NEW"})
        if p == "/api/v2/futures/batch-orders" and req.method == "POST":
            return self.v2([{"code": 200, "order": {"orderId": str(i), "clientOrderId": o.get("newClientOrderId")}}
                            for i, o in enumerate(body or [])])
        if p == "/api/v1/futures/flashClose":
            return self.v1({"code": 200, "orderId": "f1"})
        if p == "/api/v2/futures/open-algo-orders":
            return self.v2(self.tpsl if q.get("stopCategory") == "STOP_PROFIT_LOSS" else [])
        if p == "/api/v2/futures/open-orders":
            return self.v2([])
        if p == "/api/v1/futures/position/trading-stop":
            return self.v1({k: v for k, v in params.items()})
        if p == "/api/v2/futures/algo-order/update":
            return self.v2({"orderId": "t2", "symbol": SYMBOL, "type": "STOP_PROFIT_LOSS_MARKET", "status": "ORDER_NEW",
                            "stopPrice": params.get("stopPrice")})
        return httpx.Response(404, json={"code": -1000, "msg": f"fake: no route for {req.method} {p}"})
