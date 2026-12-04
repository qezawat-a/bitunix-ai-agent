"""Schemas of J-Rock's api_* tools on Toobit USDT-M futures.

Each entry is one call of the Toobit client (ToobitREST.<key>): the tool parameters use J-Rock's conventions
(symbol BTCUSDT, qty in BASE coin, side BUY/SELL + tradeSide OPEN/CLOSE, positionId BTCUSDT:LONG, stop type
LAST_PRICE/MARK_PRICE) and `toobit` names the Toobit endpoint(s) the client calls, with the API version.
Docs: https://api-docs.toobit.com/api/usdt-m-api-v2.html (v2) and
https://api-docs.toobit.com/api/usdt-m-account-and-trading.html / usdt-m-market-data.html (v1).
"""
from __future__ import annotations

from typing import Any

from .rest import KLINE_INTERVALS

DOCS_V2 = "https://api-docs.toobit.com/api/usdt-m-api-v2.html"
DOCS_V1_TRADE = "https://api-docs.toobit.com/api/usdt-m-account-and-trading.html"
DOCS_V1_MARKET = "https://api-docs.toobit.com/api/usdt-m-market-data.html"
DOCS_WS_MARKET = "https://api-docs.toobit.com/api/usdt-m-websocket-market-data.html"
DOCS_WS_ACCOUNT = "https://api-docs.toobit.com/api/usdt-m-websocket-account.html"

STOP_TYPES = ["LAST_PRICE", "MARK_PRICE"]
ORDER_TYPES = ["MARKET", "LIMIT"]
EFFECTS = ["GTC", "IOC", "FOK", "POST_ONLY"]
SIDES = ["BUY", "SELL"]
POS_SIDES = ["LONG", "SHORT"]


def P(name: str, type_: str = "string", required: bool = False, description: str = "", enum: list | None = None,
      children: list | None = None) -> dict:
    d: dict[str, Any] = {"name": name, "type": type_, "required": required, "description": description or name}
    if enum:
        d["enum"] = list(enum)
    if children:
        d["children"] = children
    return d


SYM = P("symbol", required=True, description="Contract, e.g. BTCUSDT (Toobit BTC-SWAP-USDT)")
SYM_OPT = P("symbol", description="Contract, e.g. BTCUSDT; empty = all")
PID = P("positionId", required=True, description="Position id = SYMBOL:SIDE, e.g. BTCUSDT:LONG (Toobit has no position ids)")
PID_OPT = P("positionId", description="Position id = SYMBOL:SIDE, e.g. BTCUSDT:LONG")
LIMIT = P("limit", "int", description="Rows to return (Toobit max 1000; open-order lists default to TOOBIT_LIST_LIMIT)")
START = P("startTime", "int", description="Start time, ms")
END = P("endTime", "int", description="End time, ms")
QTY = P("qty", required=True, description="Size in BASE coin (e.g. 0.01 BTC); converted to contracts (floored to the step)")


def _tp_sl(with_order: bool = True) -> list[dict]:
    out = [P("tpPrice", description="Take-profit trigger price"),
           P("tpStopType", description="TP trigger: LAST_PRICE (Toobit CONTRACT_PRICE) or MARK_PRICE; default TOOBIT_TPSL_STOP_TYPE",
             enum=STOP_TYPES),
           P("slPrice", description="Stop-loss trigger price"),
           P("slStopType", description="SL trigger: LAST_PRICE (Toobit CONTRACT_PRICE) or MARK_PRICE; default TOOBIT_TPSL_STOP_TYPE",
             enum=STOP_TYPES)]
    if with_order:
        out += [P("tpOrderType", description="Order sent when TP triggers (default MARKET)", enum=ORDER_TYPES),
                P("tpOrderPrice", description="Limit price after TP triggers (tpOrderType LIMIT)"),
                P("slOrderType", description="Order sent when SL triggers (default MARKET)", enum=ORDER_TYPES),
                P("slOrderPrice", description="Limit price after SL triggers (slOrderType LIMIT)")]
    return out


ORDER_FIELDS = [
    QTY, P("side", required=True, description="BUY or SELL. OPEN: BUY = long, SELL = short. CLOSE: the POSITION's side "
                                              "(BUY closes a long, SELL closes a short)", enum=SIDES),
    P("tradeSide", description="OPEN (default) or CLOSE", enum=["OPEN", "CLOSE"]),
    P("positionId", description="For CLOSE: SYMBOL:SIDE of the position (wins over side)"),
    P("orderType", description="MARKET or LIMIT (default: DEFAULT_ORDER_TYPE setting, MARKET)", enum=ORDER_TYPES),
    P("price", description="Limit price (LIMIT only)"),
    P("effect", description="Time in force for LIMIT (default: DEFAULT_TIME_IN_FORCE setting, GTC)", enum=EFFECTS),
    P("clientId", description="Client order id (generated if empty)"),
    *_tp_sl(),
]


def E(key: str, toobit: list[str], params: list[dict], mutating: bool = False, public: bool = False, notes: str = "",
      doc: str = DOCS_V2) -> dict:
    return {"key": key, "toobit": toobit, "params": params, "mutating": mutating, "public": public, "notes": notes, "doc": doc}


TOOL_SPEC: dict[str, dict] = {e["key"]: e for e in [
    # ---------------- market data (public, v1: Toobit has no v2 market endpoints)
    E("get_trading_pairs", ["v1 GET /api/v1/exchangeInfo"], [P("symbols", description="Comma list, e.g. BTCUSDT,ETHUSDT; empty = all")],
      public=True, doc=DOCS_V1_MARKET, notes="Rules in BASE coin: minTradeVolume, basePrecision, quotePrecision, maxLeverage, "
                                            "contractMultiplier (base coin per contract)."),
    E("get_tickers", ["v1 GET /quote/v1/contract/ticker/24hr"], [P("symbols", description="Comma list; empty = all")], public=True,
      doc=DOCS_V1_MARKET),
    E("get_depth", ["v1 GET /quote/v1/depth"], [SYM, P("limit", "int", description="Levels")], public=True, doc=DOCS_V1_MARKET,
      notes="Quantities converted to BASE coin."),
    E("get_kline", ["v1 GET /quote/v1/klines", "v1 GET /quote/v1/markPrice/klines"],
      [SYM, P("interval", required=True, description="Candle interval", enum=list(KLINE_INTERVALS)), LIMIT, START, END,
       P("type", description="LAST_PRICE (default) or MARK_PRICE candles", enum=STOP_TYPES)], public=True, doc=DOCS_V1_MARKET),
    E("get_funding_rate", ["v1 GET /api/v1/futures/fundingRate", "v1 GET /quote/v1/markPrice", "v1 GET /quote/v1/index"], [SYM],
      public=True, doc=DOCS_V1_MARKET, notes="fundingRate is in PERCENT units (Toobit fraction x 100); raw value in fundingRateFraction."),
    E("get_funding_rate_batch", ["v1 GET /api/v1/futures/fundingRate"], [], public=True, doc=DOCS_V1_MARKET),
    E("get_funding_rate_history", ["v1 GET /api/v1/futures/historyFundingRate"], [SYM, START, END, LIMIT], public=True,
      doc=DOCS_V1_MARKET),
    E("get_position_tiers", ["v1 GET /api/v1/futures/riskLimits"], [SYM], public=True, doc=DOCS_V1_MARKET),
    # ---------------- account (v1, except leverage change on v2)
    E("get_single_account", ["v1 GET /api/v1/futures/balance"], [P("marginCoin", description="Default USDT")], doc=DOCS_V1_TRADE),
    E("get_leverage_margin_mode", ["v1 GET /api/v1/futures/accountLeverage"], [SYM, P("marginCoin")], doc=DOCS_V1_TRADE),
    E("change_leverage", ["v2 POST /api/v2/futures/leverage"], [SYM, P("leverage", "int", True, "Target leverage"), P("marginCoin")],
      mutating=True),
    E("change_margin_mode", ["v1 POST /api/v1/futures/marginType"],
      [SYM, P("marginMode", required=True, description="ISOLATION or CROSS", enum=["ISOLATION", "CROSS"]), P("marginCoin")],
      mutating=True, doc=DOCS_V1_TRADE),
    E("change_position_mode", ["(none: Toobit positions are always per side)"],
      [P("positionMode", required=True, description="HEDGE only", enum=["HEDGE"])], mutating=True,
      notes="Toobit USDT-M positions are always hedge (LONG and SHORT separate); answers without calling Toobit."),
    E("adjust_position_margin", ["v1 POST /api/v1/futures/positionMargin"],
      [SYM, P("amount", required=True, description="USDT to add (positive) or remove (negative)"),
       P("side", description="LONG or SHORT", enum=POS_SIDES), PID_OPT, P("marginCoin")], mutating=True, doc=DOCS_V1_TRADE),
    E("get_trading_settings", ["v1 GET /api/v1/futures/commissionRate"], [P("symbols", required=True, description="Comma list")],
      doc=DOCS_V1_TRADE, notes="Maker/taker fee rates per symbol."),
    # ---------------- positions (v1: no v2 position endpoints)
    E("get_pending_positions", ["v1 GET /api/v1/futures/positions"], [SYM_OPT, PID_OPT], doc=DOCS_V1_TRADE,
      notes="qty in BASE coin; contracts = Toobit size."),
    E("get_history_positions", ["v1 GET /api/v1/futures/historyPositions"],
      [SYM_OPT, START, END, P("skip", "int", description="Rows to skip"), LIMIT], doc=DOCS_V1_TRADE,
      notes="realizedPNL = realizedPnlWithoutFee, fee = openFee + closeFee; funding is not reported per position (0)."),
    # ---------------- regular orders (v2)
    E("place_order", ["v2 POST /api/v2/futures/order"], [SYM, *ORDER_FIELDS], mutating=True,
      notes="HEDGE: open long BUY+OPEN, open short SELL+OPEN, close long BUY+CLOSE, close short SELL+CLOSE. TP/SL attach to "
            "opening orders only."),
    E("batch_order", ["v2 POST /api/v2/futures/batch-orders", "v2 POST /api/v2/futures/order"],
      [SYM, P("orderList", "list", True, "Orders (same fields as place_order without symbol)",
              children=[dict(f) for f in ORDER_FIELDS])], mutating=True,
      notes="Up to 10 per Toobit batch; orders that carry TP/SL are placed one by one (batch elements have no TP/SL fields)."),
    E("modify_order", ["v2 POST /api/v2/futures/order/update"],
      [P("orderId"), P("clientId"), P("qty", description="New size in BASE coin (needs symbol)"), P("price", description="New price"),
       SYM_OPT], mutating=True, notes="LIMIT orders only."),
    E("get_order_detail", ["v2 GET /api/v2/futures/order", "v2 GET /api/v2/futures/algo-order"],
      [P("orderId"), P("clientId"), P("type", description="STOP = plan order, STOP_PROFIT_LOSS = TP/SL order; empty = regular",
                                      enum=["STOP", "STOP_PROFIT_LOSS"])]),
    E("get_pending_orders", ["v2 GET /api/v2/futures/open-orders"], [SYM_OPT, P("orderId"), P("clientId"), LIMIT]),
    E("get_history_orders", ["v2 GET /api/v2/futures/history-orders", "v2 GET /api/v2/futures/history-algo-orders"],
      [SYM_OPT, P("orderId"), P("clientId"), START, END, LIMIT,
       P("type", description="empty = regular orders, STOP = plan orders, STOP_PROFIT_LOSS = TP/SL orders",
         enum=["STOP", "STOP_PROFIT_LOSS"])]),
    E("get_history_trades", ["v2 GET /api/v2/futures/user-trades"], [SYM, P("orderId"), START, END, LIMIT]),
    E("cancel_orders", ["v2 DELETE /api/v2/futures/order"],
      [SYM_OPT, P("orderList", "list", True, "Orders to cancel",
                  children=[P("orderId"), P("clientId")])], mutating=True, notes="One v2 cancel per order."),
    E("cancel_all_orders", ["v2 DELETE /api/v2/futures/batch-orders"], [SYM_OPT], mutating=True,
      notes="Regular orders only (TP/SL: cancel_all_tpsl_orders)."),
    E("flash_close_position", ["v1 POST /api/v1/futures/flashClose"], [PID, P("clientId")], mutating=True, doc=DOCS_V1_TRADE,
      notes="Cancels the position's pending orders, then closes it at market."),
    E("close_all_position", ["v1 GET /api/v1/futures/positions", "v1 POST /api/v1/futures/flashClose"], [SYM_OPT], mutating=True,
      doc=DOCS_V1_TRADE),
    # ---------------- TP/SL (create: v1 trading-stop; query/update/cancel: v2 algo orders)
    E("get_pending_tpsl_orders", ["v2 GET /api/v2/futures/open-algo-orders (stopCategory=STOP_PROFIT_LOSS)"],
      [SYM_OPT, PID_OPT, P("side", description="LONG or SHORT", enum=POS_SIDES), LIMIT],
      notes="One row per TP or SL order; tpQty/slQty empty = whole position."),
    E("get_history_tpsl_orders", ["v2 GET /api/v2/futures/history-algo-orders (stopCategory=STOP_PROFIT_LOSS)"],
      [SYM_OPT, START, END, LIMIT]),
    E("place_position_tpsl_order", ["v1 POST /api/v1/futures/position/trading-stop"], [SYM, PID, *_tp_sl(False)], mutating=True,
      doc=DOCS_V1_TRADE, notes="Whole-position TP/SL. The v2 docs: no v2 creation endpoint for position TP/SL."),
    E("modify_position_tpsl_order", ["v2 POST /api/v2/futures/algo-order/update", "v1 POST /api/v1/futures/position/trading-stop"],
      [SYM, PID, *_tp_sl(False)], mutating=True,
      notes="Amends the existing whole-position TP/SL leg (new orderId after the update); places a missing leg."),
    E("place_tpsl_order", ["v1 POST /api/v1/futures/position/trading-stop"],
      [SYM, PID, *_tp_sl(), P("tpQty", description="TP size in BASE coin"), P("slQty", description="SL size in BASE coin")],
      mutating=True, doc=DOCS_V1_TRADE,
      notes="Partial TP/SL, market trigger only (LIMIT rejected; switch with modify_tpsl_order afterwards). Each call with tpQty "
            "creates a separate TP order."),
    E("modify_tpsl_order", ["v2 POST /api/v2/futures/algo-order/update (type=STOP_PROFIT_LOSS)"],
      [P("orderId", required=True), *_tp_sl(), P("tpQty", description="New TP size in BASE coin (needs symbol)"),
       P("slQty", description="New SL size in BASE coin (needs symbol)"), SYM_OPT], mutating=True,
      notes="TP and SL are separate Toobit orders: give tp* for a TP order, sl* for an SL order. The update replaces the order "
            "(new orderId). Trailing stops cannot be updated."),
    E("cancel_tpsl_order", ["v2 DELETE /api/v2/futures/algo-order"], [P("orderId", required=True), SYM_OPT], mutating=True),
    E("cancel_all_tpsl_orders", ["v2 DELETE /api/v2/futures/batch-cancel-algo-orders (stopCategory=STOP_PROFIT_LOSS)"], [SYM],
      mutating=True),
    # ---------------- plan (conditional) orders (v2)
    E("place_plan_order", ["v2 POST /api/v2/futures/algo-order (STOP / STOP_MARKET)"],
      [SYM, QTY, P("triggerPrice", required=True, description="Trigger price (> 0)"),
       P("side", required=True, description="Same convention as place_order", enum=SIDES),
       P("tradeSide", description="OPEN (default) or CLOSE (conditional close of a fixed qty)", enum=["OPEN", "CLOSE"]),
       P("positionId", description="For CLOSE: SYMBOL:SIDE"),
       P("orderType", description="MARKET (Toobit STOP_MARKET) or LIMIT (Toobit STOP) after the trigger; default DEFAULT_ORDER_TYPE (MARKET)", enum=ORDER_TYPES),
       P("price", description="Limit price after the trigger (LIMIT)"), P("effect", enum=EFFECTS, description="LIMIT time in force"),
       P("stopType", description="Trigger price type; default TOOBIT_TPSL_STOP_TYPE", enum=STOP_TYPES), P("clientId"),
       *_tp_sl()], mutating=True,
      notes="A conditional close uses a fixed qty: it does not follow the position size."),
    E("get_pending_plan_orders", ["v2 GET /api/v2/futures/open-algo-orders (stopCategory=STOP)"], [SYM_OPT, LIMIT]),
    E("modify_plan_order", ["v2 POST /api/v2/futures/algo-order/update (type=STOP)"],
      [P("orderId", required=True), P("triggerPrice"), P("price"), P("qty", description="New size in BASE coin (needs symbol)"),
       P("orderType", enum=ORDER_TYPES, description="MARKET or LIMIT after the trigger"),
       P("stopType", enum=STOP_TYPES, description="Trigger price type"), SYM_OPT, P("clientId")], mutating=True,
      notes="The update replaces the plan order (new orderId)."),
    E("cancel_plan_order", ["v2 DELETE /api/v2/futures/algo-order"], [P("orderId", required=True), SYM_OPT], mutating=True),
]}

WS_CHANNELS: dict[str, dict] = {
    "ticker": {"toobit_topic": "realtimes", "doc": DOCS_WS_MARKET, "private": False},
    "tickers": {"toobit_topic": "wholeRealTime", "doc": DOCS_WS_MARKET, "private": False},
    "price": {"toobit_topic": "markPrice", "doc": DOCS_WS_MARKET, "private": False},
    "trade": {"toobit_topic": "trade", "doc": DOCS_WS_MARKET, "private": False},
    "depth_books": {"toobit_topic": "depth", "doc": DOCS_WS_MARKET, "private": False,
                    "note": "depth_book1 / depth_book5 / depth_book15 subscribe the same Toobit depth topic"},
    "kline": {"toobit_topic": "kline_<interval>", "doc": DOCS_WS_MARKET, "private": False,
              "note": "last-price candles only (Toobit has no mark-price kline stream)"},
    "balance": {"toobit_event": "outboundContractAccountInfo", "doc": DOCS_WS_ACCOUNT, "private": True},
    "position": {"toobit_event": "outboundContractPositionInfo", "doc": DOCS_WS_ACCOUNT, "private": True},
    "order": {"toobit_event": "contractExecutionReport", "doc": DOCS_WS_ACCOUNT, "private": True},
    "tpsl": {"toobit_event": "planExecutionReport", "doc": DOCS_WS_ACCOUNT, "private": True},
}
