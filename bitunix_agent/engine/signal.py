"""Deterministic multi-timeframe signal gate.

The agent's "confidence" used to be the LLM's opinion: the same market could be
"not valid" in one tick and "buy" in the next. This module computes it from the
indicators instead, with fixed rules, so an automated entry either passes the
numbers the user configured or does not happen.

Per timeframe, five strategies vote +1 (long), -1 (short) or 0 (neutral):
  ema_trend  close above/below EMA20 and EMA20 above/below EMA50
  macd       MACD line and histogram on the same side of the signal line
  adx_trend  ADX >= 20 and the EMA trend is up/down
  stoch_rsi  StochRSI %K crossed above/below %D, not in the exhaustion zone
  bollinger  price between the mid band and the matching outer band
Confidence = 20 x (votes agreeing with the timeframe's direction), so
3/5 = 60, 4/5 = 80, 5/5 = 100.

A signal passes when every timeframe is at or above the per-TF minimum, the
timeframes agree on one direction (TF agreement), the average confidence meets
the overall minimum, each timeframe has enough agreeing strategies, and price
is not overextended from EMA20 (no chasing a vertical move: the anti-chase
rule blocks entries more than STRATEGY_GATE_MAX_ATR away from EMA20).

A second entry path covers the pullback the strict rules can never take: when
the strict checks fail, the highest timeframe's direction (at or above the
per-TF minimum) can still enter if the entry (lowest) timeframe turns the same
way while it is within half the chase band of EMA20, and the middle timeframes
are neither strongly against nor overextended. That verdict says
entry=pullback_continuation and keeps the strict failures in strict_reasons.

Settings (env or chat `set`):
  STRATEGY_GATE=true            enforce it for entries from scheduled tasks
  STRATEGY_GATE_TIMEFRAMES=1m,5m,15m
  STRATEGY_GATE_MIN_CONF=80     average confidence
  STRATEGY_GATE_TF_MIN_CONF=60  every timeframe
  STRATEGY_GATE_TF_AGREE=3      timeframes that must agree (of all listed)
  STRATEGY_GATE_MIN_STRATEGIES=3
  STRATEGY_GATE_MAX_ATR=2       max distance from EMA20 in ATR units
"""
from __future__ import annotations

import os
from collections import Counter

from . import indicators

STRATEGIES = ("ema_trend", "macd", "adx_trend", "stoch_rsi", "bollinger")


def _f(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, default)).replace("%", "").strip())
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env_float(name, default))
    except (TypeError, ValueError):
        return default


def gate_timeframes() -> list[str]:
    raw = os.getenv("STRATEGY_GATE_TIMEFRAMES", "1m,5m,15m")
    return [x.strip() for x in raw.split(",") if x.strip()] or ["1m", "5m", "15m"]


def score_timeframe(s: dict) -> dict:
    """One timeframe's vote: direction, confidence 0-100, agreeing strategies."""
    if not s or s.get("error") or _f(s.get("last_close")) is None:
        return {"direction": None, "confidence": 0.0, "agree": 0, "strategies": {},
                "error": (s or {}).get("error", "no candle data")}
    last = _f(s["last_close"])
    e20, e50 = _f(s.get("ema20")), _f(s.get("ema50"))
    votes: dict[str, int] = {}
    votes["ema_trend"] = (1 if last > e20 > e50 else -1 if last < e20 < e50 else 0) if e20 is not None and e50 is not None else 0
    m, sig, hist = _f(s.get("macd")), _f(s.get("macd_signal")), _f(s.get("macd_hist"))
    votes["macd"] = (1 if m > sig and hist > 0 else -1 if m < sig and hist < 0 else 0) \
        if None not in (m, sig, hist) else 0
    adx, trend = _f(s.get("adx14")), s.get("trend")
    votes["adx_trend"] = (1 if trend == "up" else -1) if adx is not None and adx >= 20 and trend in ("up", "down") else 0
    k, d = _f(s.get("stoch_rsi_k")), _f(s.get("stoch_rsi_d"))
    votes["stoch_rsi"] = (1 if k > d and k < 80 else -1 if k < d and k > 20 else 0) if None not in (k, d) else 0
    mid, up, lo = _f(s.get("bb_mid")), _f(s.get("bb_upper")), _f(s.get("bb_lower"))
    votes["bollinger"] = (1 if mid < last < up else -1 if lo < last < mid else 0) \
        if None not in (mid, up, lo) else 0

    total = sum(votes.values())
    direction = "LONG" if total > 0 else "SHORT" if total < 0 else None
    agree = sum(1 for v in votes.values() if direction and v == (1 if direction == "LONG" else -1))
    atr, e20 = _f(s.get("atr14")), _f(s.get("ema20"))
    ext = round((last - e20) / atr, 2) if atr and e20 and atr > 0 else None
    return {"direction": direction, "confidence": 20.0 * agree, "agree": agree, "strategies": votes,
            "extension_atr": ext, "rsi14": s.get("rsi14"), "adx14": s.get("adx14"), "trend": trend}


def _tf_minutes(tf: str) -> float:
    """Timeframe label ('1m', '5m', '15m', '1h', '4h', '1d') in minutes; 0 when unknown."""
    s = str(tf).strip().lower()
    num = "".join(ch for ch in s if ch.isdigit() or ch == ".")
    unit = "".join(ch for ch in s if ch.isalpha())
    try:
        n = float(num) if num else 1.0
    except ValueError:
        return 0.0
    return n * {"m": 1.0, "h": 60.0, "d": 1440.0, "w": 10080.0}.get(unit[:1], 0.0)


def _pullback_continuation(per_tf: dict[str, dict], *, tf_min_conf: float, min_strategies: int,
                           max_extension_atr: float) -> str | None:
    """Trend continuation on a pullback - the setup strict all-timeframe agreement can never take,
    because during a pullback the middle timeframe is against the trend, which is exactly when a
    trend entry is cheap. The highest timeframe sets the bias, the entry (lowest) timeframe must
    turn with it and not be extended, and the middle timeframes must not be strongly against.
    Returns LONG/SHORT or None. Needs real extension data, so hand-made summaries fall back to
    the strict rules only."""
    tfs = sorted(per_tf, key=_tf_minutes)
    if len(tfs) < 2:
        return None
    entry_tf, bias_tf = tfs[0], tfs[-1]
    bias, entry = per_tf[bias_tf], per_tf[entry_tf]
    d = bias.get("direction")
    if d not in ("LONG", "SHORT") or (bias.get("confidence") or 0) < tf_min_conf or (bias.get("agree") or 0) < min_strategies:
        return None
    if entry.get("direction") != d or (entry.get("confidence") or 0) < tf_min_conf or entry.get("extension_atr") is None:
        return None
    sign = 1 if d == "LONG" else -1
    votes = entry.get("strategies") or {}
    if votes and votes.get("stoch_rsi") != sign:  # the entry TF must be turning with the bias, not exhausted
        return None
    if sign * entry["extension_atr"] > max_extension_atr / 2:  # entry inside half the chase band
        return None
    for tf in tfs[1:-1]:
        s = per_tf[tf]
        if s.get("direction") and s["direction"] != d and (s.get("confidence") or 0) >= tf_min_conf:
            return None
        ext = s.get("extension_atr")
        if ext is not None and sign * ext > max_extension_atr:
            return None
    return d


def aggregate(per_tf: dict[str, dict], *, min_conf: float = 80.0, tf_min_conf: float = 60.0,
              tf_agree: int = 3, min_strategies: int = 3, max_extension_atr: float = 2.0) -> dict:
    """Combine timeframe scores into one verdict with the reasons it failed."""
    tfs = list(per_tf)
    confs = [float(per_tf[t].get("confidence") or 0) for t in tfs]
    avg = sum(confs) / len(confs) if confs else 0.0
    counts = Counter(per_tf[t]["direction"] for t in tfs if per_tf[t].get("direction"))
    best = max(counts.values()) if counts else 0
    leaders = [d for d, c in counts.items() if c == best]
    direction = leaders[0] if len(leaders) == 1 else None
    reasons: list[str] = []
    if counts and direction is None:
        reasons.append("timeframes disagree: " + ", ".join(f"{d}={counts[d]}" for d in counts))
    if best < tf_agree:
        reasons.append(f"only {best}/{len(tfs)} timeframes agree (need {tf_agree})")
    weak = [t for t in tfs if (per_tf[t].get("confidence") or 0) < tf_min_conf]
    if weak:
        reasons.append(f"below per-TF minimum {tf_min_conf:g}: " + ", ".join(f"{t}={per_tf[t].get('confidence', 0):g}" for t in weak))
    if avg < min_conf:
        reasons.append(f"average confidence {avg:.0f} < {min_conf:g}")
    few = [t for t in tfs if (per_tf[t].get("agree") or 0) < min_strategies]
    if few:
        reasons.append(f"fewer than {min_strategies} agreeing strategies: " + ", ".join(f"{t}={per_tf[t].get('agree', 0)}" for t in few))
    if direction:
        chased = []
        for t in tfs:
            ext = per_tf[t].get("extension_atr")
            if ext is None:
                continue
            if (direction == "LONG" and ext >= max_extension_atr) or (direction == "SHORT" and ext <= -max_extension_atr):
                chased.append(f"{t}={ext:+.2f}")
        if chased:
            reasons.append(f"overextended, chasing the move ({', '.join(chased)} ATR from EMA20; max {max_extension_atr:g})")
    passed = not reasons and direction is not None
    pull = None if passed else _pullback_continuation(per_tf, tf_min_conf=tf_min_conf,
                                                     min_strategies=min_strategies, max_extension_atr=max_extension_atr)
    if pull:
        direction, passed = pull, True
    return {"ok": True, "pass": passed, "direction": direction if passed else None,
            "avg_confidence": round(avg, 1), "agreement": f"{best}/{len(tfs)}",
            "entry": "pullback_continuation" if pull else "strict",
            "rules": {"timeframes": tfs, "min_confidence": min_conf, "tf_min_confidence": tf_min_conf,
                      "tf_agree": tf_agree, "min_strategies": min_strategies, "max_extension_atr": max_extension_atr},
            "reasons": [] if pull else reasons, "strict_reasons": reasons if pull else [], "timeframes": per_tf}


async def evaluate(engine, symbol: str, timeframes: list[str] | None = None, **overrides) -> dict:
    """Fetch candles for every timeframe and return the gate verdict."""
    tfs = timeframes or gate_timeframes()
    params = {"min_conf": _env_float("STRATEGY_GATE_MIN_CONF", 80.0),
              "tf_min_conf": _env_float("STRATEGY_GATE_TF_MIN_CONF", 60.0),
              "tf_agree": _env_int("STRATEGY_GATE_TF_AGREE", len(tfs)),
              "min_strategies": _env_int("STRATEGY_GATE_MIN_STRATEGIES", 3),
              "max_extension_atr": _env_float("STRATEGY_GATE_MAX_ATR", 2.0)}
    params.update({k: v for k, v in overrides.items() if v is not None})
    per_tf: dict[str, dict] = {}
    for tf in tfs:
        try:
            candles = await engine.rest.get_kline(symbol=symbol, interval=tf, limit=200)
            per_tf[tf] = score_timeframe(indicators.summarize(candles))
        except Exception as e:  # fail closed: no data means no entry
            per_tf[tf] = {"direction": None, "confidence": 0.0, "agree": 0, "strategies": {}, "error": str(e)}
    out = aggregate(per_tf, **params)
    out["symbol"] = symbol
    return out
