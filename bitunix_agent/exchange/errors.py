"""Toobit USDT-M futures error codes (official table, https://api-docs.toobit.com/api/usdt-m-error-codes.html, read
2026-12-04), each with a machine hint the agent uses to self-correct, and the exception types every layer catches."""
from __future__ import annotations

from typing import Any

ERROR_CODES: dict[int, str] = {
    -1000: "UNKNOWN", -1001: "DISCONNECTED", -1002: "UNAUTHORIZED", -1003: "TOO_MANY_REQUESTS",
    -1005: "NO_PERMISSION", -1006: "UNEXPECTED_RESP", -1007: "TIMEOUT", -1014: "UNKNOWN_ORDER_COMPOSITION",
    -1015: "TOO_MANY_ORDERS", -1016: "SERVICE_SHUTTING_DOWN", -1020: "UNSUPPORTED_OPERATION",
    -1021: "INVALID_TIMESTAMP", -1022: "INVALID_SIGNATURE", -1023: "BIND_IP_WHITE_LIST_FIRST",
    -1031: "FEATURE_SUSPENDED", -1100: "ILLEGAL_CHARS", -1101: "TOO_MANY_PARAMETERS",
    -1102: "MANDATORY_PARAM_EMPTY_OR_MALFORMED", -1103: "UNKNOWN_PARAM", -1104: "UNREAD_PARAMETERS",
    -1105: "PARAM_EMPTY", -1106: "PARAM_NOT_REQUIRED", -1107: "API_KEY_EMPTY", -1111: "BAD_PRECISION",
    -1112: "NO_DEPTH", -1114: "TIF_NOT_REQUIRED", -1115: "INVALID_TIF", -1116: "INVALID_ORDER_TYPE",
    -1117: "INVALID_SIDE", -1118: "EMPTY_NEW_CL_ORD_ID", -1119: "EMPTY_ORG_CL_ORD_ID", -1120: "BAD_INTERVAL",
    -1121: "BAD_SYMBOL", -1125: "INVALID_LISTEN_KEY", -1127: "MORE_THAN_XX_HOURS",
    -1128: "OPTIONAL_PARAMS_BAD_COMBO", -1129: "ORDER_DOWNLOAD_TIME_RANGE_EXCEED_ONE_YEAR",
    -1130: "INVALID_PARAMETER", -1131: "INSUFFICIENT_BALANCE", -1132: "ORDER_PRICE_TOO_HIGH",
    -1133: "ORDER_PRICE_TOO_SMALL", -1134: "ORDER_PRICE_PRECISION_TOO_LONG", -1135: "ORDER_QUANTITY_TOO_BIG",
    -1136: "ORDER_QUANTITY_TOO_SMALL", -1137: "ORDER_QUANTITY_PRECISION_TOO_LONG", -1138: "ORDER_PRICE_WAVE_EXCEED",
    -1139: "ORDER_HAS_FILLED", -1140: "ORDER_AMOUNT_TOO_SMALL", -1141: "ORDER_DUPLICATED", -1142: "ORDER_CANCELLED",
    -1143: "ORDER_NOT_FOUND_ON_ORDER_BOOK", -1144: "ORDER_LOCKED", -1145: "ORDER_NOT_SUPPORT_CANCELLATION",
    -1146: "ORDER_CREATION_TIMEOUT", -1147: "ORDER_CANCELLATION_TIMEOUT", -1148: "ORDER_AMOUNT_PRECISION_TOO_LONG",
    -1149: "CREATE_ORDER_FAILED", -1150: "CANCEL_ORDER_FAILED", -1151: "SYMBOL_PROHIBIT_ORDER",
    -1153: "USER_NOT_EXIST", -1156: "ORDER_QUANTITY_INVALID", -1157: "SYMBOL_API_TRADING_NOT_AVAILABLE",
    -1158: "CREATE_LIMIT_MAKER_ORDER_FAILED", -1161: "REDUCE_MARGIN_FORBIDDEN", -1164: "ERROR_AUTO_ADD_MARGIN",
    -1165: "INVALID_STOP_TYPE", -1166: "INVALID_CALLBACK_TYPE", -1170: "FINANCE_ACCOUNT_EXIST",
    -1171: "ACCOUNT_NOT_EXIST", -1172: "BALANCE_TRANSFER_FAILED", -1181: "WITHDRAW_NOT_ALLOW",
    -1182: "DEPOSIT_NOT_ALLOW", -1193: "ORDER_COUNT_LIMIT", -1194: "MARKET_ORDER_FORBIDDEN",
    -1195: "LIMIT_ORDER_PRICE_TOO_SMALL", -1196: "LIMIT_ORDER_PRICE_TOO_BIG", -1197: "LIMIT_ORDER_BUY_PRICE_TOO_BIG",
    -1198: "LIMIT_ORDER_SELL_PRICE_TOO_SMALL", -1199: "ORDER_BUY_QUANTITY_TOO_SMALL",
    -1200: "ORDER_BUY_QUANTITY_TOO_BIG", -1201: "LIMIT_ORDER_SELL_PRICE_TOO_BIG",
    -1202: "ORDER_SELL_QUANTITY_TOO_SMALL", -1203: "ORDER_SELL_QUANTITY_TOO_BIG", -1204: "NOT_AUTHORIZED_ACCOUNT",
    -1205: "SAME_ACCOUNT_NOT_TRANSFER", -1206: "ORDER_AMOUNT_TOO_BIG", -1207: "PLAN_ORDER_COUNT_LIMIT",
    -1208: "STOP_PROFIT_LOSS_ORDER_COUNT_LIMIT", -1209: "STOP_PROFIT_LOSS_POSITION_TOTAL_LIMIT",
    -1210: "DYNAMIC_STOP_PROFIT_LONG_FALL_QUANTITY_HIGH", -1211: "DYNAMIC_STOP_PROFIT_LONG_ACTIVE_PRICE_LOW",
    -1212: "DYNAMIC_STOP_PROFIT_SHORT_ACTIVE_PRICE_HIGH", -1213: "ACCOUNT_SYMBOL_NOT_MATCH",
    -1214: "ORDER_FUTURES_TRADE_BAN_OPEN", -1215: "ORDER_FUTURES_TRADE_BAN_CLOSE", -1216: "TRANSFER_LIMIT_FAILED",
    -1217: "STOP_ORDER_BUY_PRICE_TOO_BIG", -1300: "DUPLICATED_TRANSFER_ID", -1400: "API_VOUCHER_TYPE_NOT_ALLOWED",
    -1401: "API_USE_VOUCHER_AGENT_NOT_ALLOWED", -1402: "API_VOUCHER_QUERY_FAILED",
    -1403: "API_VOUCHER_RECEIVE_FAILED", -1404: "API_VOUCHER_AGENT_CONFIG_FAILED", -1405: "API_VOUCHER_NOT_FOUND",
    -1406: "API_VOUCHER_USING", -1407: "API_VOUCHER_NOT_REACHING_THE_THRESHOLD",
    -1408: "API_VOUCHER_ASSET_LESS_THAN_ZERO", -1409: "API_VOUCHER_STATUS_ERROR",
    -1410: "API_VOUCHER_SYSTEM_ACCOUNT_INSUFFICIENT_BALANCE", -1411: "API_VOUCHER_TRANSFER_ING",
    -1412: "API_VOUCHER_NON_MERGE", -1413: "API_VOUCHER_TRADE_RATE_NOT_MATCH",
    -1414: "API_VOUCHER_FEE_RULE_NOT_MATCH", -1415: "API_VOUCHER_TOKEN_NOT_MATCH",
    -1416: "API_VOUCHER_BATCH_RECEIVE_INSUFFICIENT_BALANCE",
    -1417: "API_VOUCHER_BATCH_RECEIVE_NOT_REACHING_THE_THRESHOLD", -2010: "NEW_ORDER_REJECTED",
    -2011: "CANCEL_REJECTED", -2013: "NO_SUCH_ORDER", -2014: "BAD_API_KEY_FMT", -2015: "REJECTED_MBX_KEY",
    -2016: "NO_TRADING_WINDOW", -2017: "API_KEY_EXPIRED", -2018: "API_KEY_SUSPENDED", -3000: "OPTION_NOT_EXIST",
    -3001: "OPTION_HAS_EXPIRED", -3002: "OPTION_ORDER_POSITION_LIMIT", -3050: "CREATE_API_KEY_EXCEED_LIMIT",
    -3051: "SUB_USER_TOTAL_ASSETS_EXCEEDING", -3052: "SUB_USER_ID_ERROR", -3101: "OPEN_MARGIN_ACCOUNT_ERROR",
    -3102: "GET_MARGIN_SAFETY_ERROR", -3103: "RISK_IS_NOT_EXIT", -3105: "MARGIN_TOKEN_NOT_BORROW",
    -3107: "MARGIN_TOKEN_NOT_WITHDRAW", -3108: "GET_AVAIL_WITHDRAW_ERROR", -3109: "MARGIN_WITHDRAW_ERROR",
    -3110: "MARGIN_AVAIL_WITHDRAW_NOT_ENOUGH_FAILED", -3116: "REPAY_ERROR", -3117: "GET_MARGIN_ALL_POSITION_ERROR",
    -3120: "GET_REPAY_ORDER_ERROR", -3124: "POSITION_AND_ORDER_DATA_ERROR",
    -3125: "POSITION_SIZE_CANNOT_MEET_TARGET_LEVERAGE_ERROR", -3126: "ADJUST_LEVERAGE_FAIL",
    -3127: "ADJUST_LEVERAGE_TIMEOUT", -3128: "ADJUST_MARGIN_TYPE_CHECK_FAILED",
    -3129: "CONE_FUTURES_CHANGE_POSITION_TYPE_ERROR", -3130: "ORDER_REJECT_FUTURES_ORDER_MARGIN_INSUFFICIENT",
    -3131: "LEVERAGE_REDUCTION_IS_NOT_SUPPORTED", -3132: "ORDER_FUTURES_LEVERAGE_INVALID",
    -3133: "LEVERAGE_OPEN_ORDERS_EXCEEDS_THE_LIMIT", -3136: "QUICK_SYMBOL_ACTIVITY_LIMIT_BUY_IOC_ONLY",
    -3137: "OPEN_COUNTDOWN_NOT_OVER", -3138: "OPEN_ACTIVITY_PRE_HOLD_HANDLING",
    -3139: "OPEN_ACTIVITY_MAX_AMOUNT_LIMIT", -3140: "OPEN_ACTIVITY_MIN_AMOUNT_LIMIT",
    -3141: "ORDER_SPL_ERR_LONG_STOP_PROFIT_PRICE", -3142: "ORDER_SPL_ERR_LONG_STOP_LOSS_PRICE",
    -3143: "ORDER_SPL_ERR_SHORT_STOP_PROFIT_PRICE", -3144: "ORDER_SPL_ERR_SHORT_STOP_LOSS_PRICE",
    -3145: "NO_POSITION", -3147: "PREVIOUS_TRANSFER_IS_BEING_PROCESSED", -3148: "POSITION_MAX_FUTURES_RISK_LIMIT",
    -3149: "REDUCE_MARGIN_INVALID", -3150: "MARGIN_ADJUSTMENT_IS_NOT_SUPPORTED_FOR_CROSS",
    -3151: "SEPARATE_POSITION_MODE_NOT_SUPPORTED", -3152: "SEPARATE_POSITION_WITH_WRONG_MODE",
    -3153: "WHOLE_POSITION_WITH_WRONG_MODE",
    -100010: "Invalid Symbols",
}
ERROR_CODES[-1006] += " (execution status unknown)"
ERROR_CODES[-1007] += " (execution status unknown)"

FIX_HINTS: dict[int, str] = {
    -1003: "Rate limit hit; the client backs off until X-Api-Limit-Reset-Timestamp. Poll less, use WebSocket data.",
    -1015: "Order rate limit (60 per 2 s) hit; wait and send fewer orders.",
    -1021: "Clock drift; the client re-syncs with GET /api/v1/time and retries once.",
    -1022: "Signature mismatch: check TOOBIT_API_SECRET (and TOOBIT_API_KEY).",
    -1023: "Add this server's IP to the Toobit API key whitelist.",
    -1107: "Set TOOBIT_API_KEY and TOOBIT_API_SECRET.",
    -1121: "Unknown symbol. Use get_trading_pairs (BTCUSDT maps to BTC-SWAP-USDT).",
    -100010: "Unknown symbol. Use get_trading_pairs (BTCUSDT maps to BTC-SWAP-USDT).",
    -1131: "Insufficient balance: reduce qty or leverage need, check get_single_account.available.",
    -1136: "Qty below the contract minimum: check minTradeVolume in get_trading_pairs.",
    -1137: "Qty precision too long: round to basePrecision.",
    -1134: "Price precision too long: round to quotePrecision.",
    -1138: "Price outside the allowed band around mark price (priceProtectScope).",
    -1141: "Duplicate client order id: query the order (get_order_detail with clientId) before sending again.",
    -2013: "No such order: check the orderId (an amended TP/SL or plan order gets a NEW orderId).",
    -3145: "No position on that symbol/side.",
}
RETRYABLE_CODES = {-1003, -1015, -1021}   # rejected before execution: safe to retry even for orders


class ExchangeError(Exception):
    """Base error."""


class ValidationError(ExchangeError):
    """Request rejected locally before reaching the exchange."""

    def __init__(self, endpoint: str, problems: list[str]):
        self.endpoint = endpoint
        self.problems = problems
        super().__init__(f"{endpoint}: " + "; ".join(problems))

    def to_dict(self) -> dict[str, Any]:
        return {"error": "validation", "endpoint": self.endpoint, "problems": self.problems,
                "hint": "Fix the listed fields and call again."}


class ExchangeAPIError(ExchangeError):
    """An error answer from Toobit (code + msg), with the official name and a fix hint."""

    def __init__(self, code: int, msg: str, endpoint: str = "", request: dict | None = None, http_status: int = 200):
        self.code = int(code) if str(code).lstrip("-").isdigit() else code
        self.msg = msg
        self.endpoint = endpoint
        self.request = request or {}
        self.http_status = http_status
        self.official = ERROR_CODES.get(self.code, "Toobit error")
        self.hint = FIX_HINTS.get(self.code, "")
        super().__init__(f"[{code}] {msg} ({self.official}) @ {endpoint}" + (f" | fix: {self.hint}" if self.hint else ""))

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES

    def to_dict(self) -> dict[str, Any]:
        return {"error": "exchange", "code": self.code, "msg": self.msg, "official": self.official,
                "hint": self.hint, "endpoint": self.endpoint, "request": self.request}


class ExchangeNetworkError(ExchangeError):
    def __init__(self, endpoint: str, detail: str, state_unknown: bool = False, client_id: str | None = None):
        self.endpoint = endpoint
        self.state_unknown = state_unknown
        self.client_id = client_id
        msg = f"network error on {endpoint}: {detail}"
        if state_unknown:
            msg += f". The order may or may not have been placed; check get_order_detail(clientId={client_id!r})."
        super().__init__(msg)

    def to_dict(self) -> dict[str, Any]:
        return {"error": "network", "endpoint": self.endpoint, "detail": str(self), "state_unknown": self.state_unknown,
                "clientId": self.client_id}
