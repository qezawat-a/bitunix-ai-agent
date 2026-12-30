"""Signal scanner + auto-entry, in code (no LLM decides anything here).

Every SCANNER_SCAN_SEC seconds, for each symbol in SCANNER_SYMBOLS and each timeframe in SCANNER_TIMEFRAMES, five
strategies vote LONG / SHORT / none:
  1. EMA trend      close > EMA20 > EMA50 (LONG) / close < EMA20 < EMA50 (SHORT)
  2. MACD           histogram > 0 and MACD > signal / the opposite
  3. RSI momentum   RSI14 in 55..78 (LONG) / 22..45 (SHORT)  (no entry into an exhausted extreme)
  4. Mean / VWAP    close above BB mid and VWAP / below both
  5. StochRSI       K > D and K < 85 / K < D and K > 15
A timeframe's direction is the side with more votes. Its confidence = votes/5*100, +10 when ADX >= 25 (trending),
-10 when ADX < 18 (choppy), clamped 0..100.

ENTRY GATE (all must hold, every number is a setting):
  - at least SCANNER_TF_AGREE timeframes point the same way,
  - each of them has >= SCANNER_MIN_STRATEGIES votes and confidence >= SCANNER_TF_MIN_CONF,
  - the average confidence of the timeframes is >= SCANNER_MIN_CONF,
  - fewer than SCANNER_MAX_POSITIONS positions are open.
  - the gate has passed on SCANNER_CONFIRM_TICKS consecutive scans (persistence — a 1-second spike
    cannot survive two scans, while a real move needs no fixed cooldown to re-enter),
  - entry_quality() rejects wick spikes, instantaneous jumps, EMA-extension chasing, thin volume,
    and trades against the slowest timeframe,
  - auto-entry pauses for SCANNER_LOSS_HALT_SEC after SCANNER_MAX_LOSS_STREAK consecutive losing closes.
Votes use CLOSED candles only: appending the same live tick to every timeframe made 3/3 agreement
just one data point echoed 15 times, so a 1-second spike opened a market order at its peak.
Then it opens a MARKET order right away (no waiting for the user) with SCANNER_MARGIN_USDT margin (capped by the
available balance, raised to the exchange minimum when that fits), SCANNER_LEVERAGE, SCANNER_MARGIN_MODE, and TP/SL
from the signal: SL behind the nearest swing (min 2 ATR, max 3 ATR, always inside the liquidation distance),
TP = SL distance x R:R, where R:R grows from 1.5 to 3 with the signal's strength. TP/SL trigger SCANNER_TPSL_TRIGGER.
The risk guard is never bypassed: when it blocks, the alert says why.
Breakeven / trailing are done by the monitor's guard (AUTO_GUARD_BE_ROI / AUTO_GUARD_TRAIL_ROI).
"""
from __future__ import annotations

import logging
import os
import time

from . import indicators as ind

log = logging.getLogger("bitunix.scanner")

DEFAULTS = {
    "SCANNER": "off", "SCANNER_SYMBOLS": "SKYAIUSDT", "SCANNER_TIMEFRAMES": "1m,5m,15m",
    "SCANNER_MIN_CONF": "80", "SCANNER_TF_MIN_CONF": "60", "SCANNER_MIN_STRATEGIES": "2", "SCANNER_TF_AGREE": "3",
    "SCANNER_LEVERAGE": "40", "SCANNER_MARGIN_MODE": "CROSS", "SCANNER_MARGIN_USDT": "90", "SCANNER_MARGIN_PCT": "0",
    "SCANNER_SCAN_SEC": "15", "SCANNER_REPORT_SEC": "60", "SCANNER_MAX_POSITIONS": "1",
    "SCANNER_TPSL_TRIGGER": "LAST_PRICE", "SCANNER_COOLDOWN_SEC": "0",
    "SCANNER_CONFIRM_TICKS": "2", "SCANNER_MAX_TICK_ATR": "0.5", "SCANNER_MAX_EXT_ATR": "1.5",
    "SCANNER_MAX_LOSS_STREAK": "3", "SCANNER_LOSS_HALT_SEC": "900",
}


def cfg(name: str) -> str:
    v = os.getenv(name)
    return DEFAULTS.get(name, "") if v is None or v.strip() == "" else v.strip()


def cfg_f(name: str) -> float:
    try:
        return float(cfg(name).replace("%", "").replace("x", "").replace("X", ""))
    except ValueError:
        return float(DEFAULTS[name])


def enabled() -> bool:
    return cfg("SCANNER").lower() in ("1", "on", "true", "yes")


def config() -> dict:
    return {k: cfg(k) for k in DEFAULTS}


# ---------------------------------------------------------------- strategies (pure functions)
def vote(candles: list[dict]) -> dict:
    """The five strategy votes and the timeframe verdict for one candle list (oldest first)."""
    h = [float(c["high"]) for c in candles]
    lo = [float(c["low"]) for c in candles]
    c = [float(x["close"]) for x in candles]
    v = [float(x.get("baseVol") or 0) for x in candles]
    if len(c) < 60:
        return {"error": f"need 60 candles, got {len(c)}", "direction": None, "confidence": 0, "votes": {}}
    last = c[-1]
    e20, e50 = ind.ema(c, 20)[-1], ind.ema(c, 50)[-1]
    m, s, hist = ind.macd(c)
    r = ind.rsi(c)[-1]
    up, mid, low = ind.bollinger(c)
    vw = ind.vwap(h, lo, c, v)[-1] if any(v) else None
    k, d = ind.stoch_rsi(c)
    adx = ind.adx(h, lo, c)
    a = ind.atr(h, lo, c)[-1]

    def side(long_ok, short_ok):
        return "LONG" if long_ok else "SHORT" if short_ok else None

    votes = {
        "ema_trend": side(e20 is not None and e50 is not None and last > e20 > e50,
                          e20 is not None and e50 is not None and last < e20 < e50),
        "macd": side(hist[-1] is not None and hist[-1] > 0 and m[-1] > s[-1],
                     hist[-1] is not None and hist[-1] < 0 and m[-1] < s[-1]),
        "rsi": side(r is not None and 55 <= r <= 78, r is not None and 22 <= r <= 45),
        "mean_vwap": side(mid[-1] is not None and last > mid[-1] and (vw is None or last > vw),
                          mid[-1] is not None and last < mid[-1] and (vw is None or last < vw)),
        "stoch_rsi": side(k is not None and d is not None and k > d and k < 85,
                          k is not None and d is not None and k < d and k > 15),
    }
    nl = sum(1 for x in votes.values() if x == "LONG")
    ns = sum(1 for x in votes.values() if x == "SHORT")
    direction = "LONG" if nl > ns else "SHORT" if ns > nl else None
    agree = max(nl, ns) if direction else 0
    conf = agree / 5 * 100
    if direction and adx is not None:
        conf += 10 if adx >= 25 else -10 if adx < 18 else 0
    conf = max(0.0, min(100.0, conf))
    highs, lows = ind.swing_levels(h, lo)
    return {"direction": direction, "agree": agree, "confidence": round(conf, 1), "votes": votes,
            "adx": None if adx is None else round(adx, 1), "rsi": None if r is None else round(r, 1),
            "atr": a, "price": last, "swing_highs": highs, "swing_lows": lows}


def gate(tfs: dict[str, dict], *, min_conf: float, tf_min_conf: float, min_strategies: int, tf_agree: int) -> dict:
    """Decide the trade from the per-timeframe verdicts. Returns ok, direction, confidence and the exact reason."""
    dirs = [t.get("direction") for t in tfs.values()]
    nl, ns = dirs.count("LONG"), dirs.count("SHORT")
    direction = "LONG" if nl > ns else "SHORT" if ns > nl else None
    confs = [float(t.get("confidence") or 0) for t in tfs.values()]
    avg = round(sum(confs) / len(confs), 1) if confs else 0.0
    out = {"ok": False, "direction": direction, "confidence": avg, "reasons": []}
    if not direction:
        out["reasons"].append("timeframes have no common direction")
        return out
    same = [iv for iv, t in tfs.items() if t.get("direction") == direction]
    if len(same) < tf_agree:
        out["reasons"].append(f"only {len(same)} of {len(tfs)} timeframes {direction} (need {tf_agree})")
    for iv in same:
        t = tfs[iv]
        if t.get("agree", 0) < min_strategies:
            out["reasons"].append(f"{iv}: {t.get('agree', 0)}/5 strategies (need {min_strategies})")
        if float(t.get("confidence") or 0) < tf_min_conf:
            out["reasons"].append(f"{iv}: confidence {t.get('confidence')} < {tf_min_conf:g}")
    if avg < min_conf:
        out["reasons"].append(f"average confidence {avg} < {min_conf:g}")
    out["ok"] = not out["reasons"]
    return out


def levels(direction: str, price: float, tf: dict, confidence: float, min_conf: float, leverage: float,
           mmr: float = 0.005) -> dict:
    """Signal-based SL/TP: SL behind the nearest swing (1.2..3 ATR, inside the liquidation distance),
    TP = SL distance x R:R, R:R 1.5 (signal just passed the gate) .. 3 (confidence 100)."""
    a = float(tf.get("atr") or 0) or price * 0.004
    long = direction == "LONG"
    swings = [x for x in (tf.get("swing_lows") if long else tf.get("swing_highs")) or [] if (x < price if long else x > price)]
    struct = (abs(price - (max(swings) if long else min(swings))) + 0.2 * a) if swings else 2.0 * a
    sl_dist = min(max(struct, 2.0 * a), 3 * a)
    # Isolated liquidation distance is price*(1/leverage - maintenance margin), NOT price/leverage:
    # ignoring mmr puts the stop beyond liquidation on high-mmr pairs (e.g. -3.2% stop vs -2.47% liq at 25x).
    liq_dist = price * max(1.0 / max(leverage, 1.0) - float(mmr or 0), 0.0)
    sl_dist = min(sl_dist, 0.8 * liq_dist)  # cross liquidation is further away, so this stays the safe side
    strength = 0.0 if confidence <= min_conf else min(1.0, (confidence - min_conf) / max(100 - min_conf, 1e-9))
    rr = 1.5 + 1.5 * strength
    tp_dist = sl_dist * rr
    sl = price - sl_dist if long else price + sl_dist
    tp = price + tp_dist if long else price - tp_dist
    return {"take_profit": tp, "stop_loss": sl, "rr": round(rr, 2), "sl_pct": round(sl_dist / price * 100, 3),
            "tp_pct": round(tp_dist / price * 100, 3)}


# ---------------------------------------------------------------- the loop body
class Scanner:
    def __init__(self, engine, broadcast):
        self.engine, self.broadcast = engine, broadcast
        self.last: dict[str, dict] = {}
        self._last_report = 0.0
        self._last_entry: dict[str, float] = {}
        self._seen_positions: dict[str, dict] = {}  # symbol -> {"pid", "pnl"} last seen open on previous tick
        self._last_close: dict[str, float] = {}     # symbol -> ts when its position was last seen closing
        self._pending: dict[str, dict] = {}         # symbol -> {"direction", "streak"} for persistence
        self._loss_streak = 0                       # consecutive losing closes (account-wide, scanner symbols seen)
        self._halt_until = 0.0                      # auto-entry paused until this ts after a loss streak

    async def candles(self, symbol: str, interval: str) -> list[dict]:
        # Closed candles only (get_kline returns only closed candles per the official changelog).
        # A synthetic forming candle from a single live tick used to be appended to EVERY timeframe,
        # so one 1-second price spike flipped all 5 strategies on all 3 timeframes at the same instant.
        return list(await self.engine.rest.get_kline(symbol=symbol, interval=interval,
                                                     limit=200, type="LAST_PRICE") or [])

    def persistence(self, symbol: str, g: dict) -> tuple[bool, str]:
        """Require the gate to pass on N consecutive scans in the same direction. A momentary spike
        disappears by the next scan; a durable move is confirmed without any fixed time cooldown."""
        need = max(1, int(cfg_f("SCANNER_CONFIRM_TICKS")))
        if need <= 1:
            return True, ""
        if not g.get("ok") or not g.get("direction"):
            self._pending.pop(symbol, None)
            return False, "; ".join(g.get("reasons") or ["no signal"])
        p = self._pending.get(symbol)
        if not p or p.get("direction") != g["direction"]:
            p = {"direction": g["direction"], "streak": 1}
            self._pending[symbol] = p
        else:
            p["streak"] = int(p.get("streak", 0)) + 1
        if p["streak"] < need:
            return False, f"confirming {g['direction']} {p['streak']}/{need} scans (persistence)"
        return True, ""

    async def entry_quality(self, symbol: str, direction: str, res: dict, price: float) -> tuple[bool, str]:
        """Reject spikes and low-quality breakouts BEFORE a market order is sent."""
        try:
            cs = await self.engine.rest.get_kline(symbol=symbol, interval="1m", limit=30, type="LAST_PRICE")
        except Exception:
            return False, "no 1m candles to judge entry quality"
        if not cs:
            return False, "no 1m candles to judge entry quality"
        long = direction == "LONG"
        last_c = cs[-1]
        ref = float(last_c["close"])
        h, l = [float(x["high"]) for x in cs], [float(x["low"]) for x in cs]
        c = [float(x["close"]) for x in cs]
        atr_list = ind.atr(h, l, c)
        atr = float(atr_list[-1] or 0) or ref * 0.004
        step = max(0.1, float(cfg_f("SCANNER_MAX_TICK_ATR")))
        # 1) Instantaneous jump since the last closed candle — a 1-second liquidity spike, not a trend.
        jump = abs(price - ref)
        if jump > step * atr:
            return False, (f"instant jump {jump:.6g} > {step:g} ATR({atr:.6g}) since last 1m close — "
                           "spike/wick, not a confirmed move")
        # 2) Rejection wick on the last CLOSED 1m candle, against the trade direction: the other side
        #    already pushed price back from the extreme within that candle. (A single last-price tick
        #    cannot show a forming candle's wick — the instantaneous-jump check above covers that.)
        o_last = float(last_c.get("open") or ref)
        body_last = abs(ref - o_last)
        if long:
            wick = float(last_c["high"]) - max(o_last, ref)
            if wick > max(body_last, 0.5 * atr):
                return False, f"upper rejection wick {wick:.6g} on last closed 1m (body {body_last:.6g}) — LONG already rejected here"
        else:
            wick = min(o_last, ref) - float(last_c["low"])
            if wick > max(body_last, 0.5 * atr):
                return False, f"lower rejection wick {wick:.6g} on last closed 1m (body {body_last:.6g}) — SHORT already rejected here"
        # 3) Chasing the top/bottom: too far from the 1m EMA20 on a volatile altcoin.
        e20 = ind.ema(c, 20)[-1]
        if e20 is not None:
            ext = (price - e20) if long else (e20 - price)
            max_ext = max(0.5, float(cfg_f("SCANNER_MAX_EXT_ATR")))
            if ext > max_ext * atr:
                return False, f"extended {ext:.6g} > {max_ext:g} ATR from EMA20 — chasing the extreme"
        # 4) Volume confirmation: a breakout with no volume behind it is a fakeout.
        vols = [float(x.get("baseVol") or 0) for x in cs]
        avg = sum(vols[-10:]) / max(len(vols[-10:]), 1)
        if avg > 0 and max(vols[-3:]) < 0.8 * avg:
            return False, f"volume dry (recent max below 80% of 10-candle avg {avg:.4g}) — no volume confirmation"
        # 5) Slowest timeframe must not contradict the trade (closed candles, independent of 1m).
        tfs = res.get("timeframes") or {}
        slow = tfs[sorted(tfs, key=_iv_sec)[-1]] if tfs else {}
        if slow.get("direction") and slow["direction"] != direction:
            return False, f"slowest timeframe points {slow['direction']}, against {direction}"
        return True, ""

    async def analyse(self, symbol: str) -> dict:
        tfs = {}
        for iv in [x.strip() for x in cfg("SCANNER_TIMEFRAMES").replace(" ", "").split(",") if x.strip()]:
            try:
                tfs[iv] = vote(await self.candles(symbol, iv))
            except Exception as e:
                tfs[iv] = {"error": str(e), "direction": None, "confidence": 0, "agree": 0}
        g = gate(tfs, min_conf=cfg_f("SCANNER_MIN_CONF"), tf_min_conf=cfg_f("SCANNER_TF_MIN_CONF"),
                 min_strategies=int(cfg_f("SCANNER_MIN_STRATEGIES")), tf_agree=int(cfg_f("SCANNER_TF_AGREE")))
        res = {"symbol": symbol, "time": time.time(), "timeframes": tfs, "gate": g}
        self.last[symbol] = res
        return res

    def _record_close(self, net_pnl: float | None) -> bool:
        """Update the consecutive-loss streak from a closed trade's net PnL. Returns True when this
        close trips the halt. A scratch (~0) neither extends nor breaks the streak; a win resets it."""
        if net_pnl is None:
            return False
        if net_pnl > 0:
            self._loss_streak = 0
            return False
        if net_pnl == 0:
            return False
        self._loss_streak += 1
        max_streak = int(cfg_f("SCANNER_MAX_LOSS_STREAK"))
        if max_streak > 0 and self._loss_streak >= max_streak:
            self._halt_until = time.time() + max(0.0, float(cfg_f("SCANNER_LOSS_HALT_SEC")))
            return True
        return False

    async def _close_net_pnl(self, symbol: str, pid: str, last_pnl: float | None) -> float | None:
        """Net PnL (realized - fee + funding, same formula as performance_report) for a just-closed
        position. Falls back to the last while-open unrealized snapshot when history has no row yet."""
        rest = getattr(self.engine, "rest", None)
        fetch = getattr(rest, "get_history_positions", None)
        if fetch is not None:
            try:
                page = await fetch(symbol=symbol, positionId=pid, limit=5)
                rows = page.get("positionList", []) if isinstance(page, dict) else (page or [])
                row = next((r for r in rows if str(r.get("positionId")) == pid), rows[0] if len(rows) == 1 else None)
                if row is not None:
                    return (float(row.get("realizedPNL") or 0) - float(row.get("fee") or 0)
                            + float(row.get("funding") or 0))
            except Exception:
                pass
        return last_pnl

    async def _watch_closes(self):
        """Stamp the close time of any position that disappeared since the last tick (per symbol),
        so enter() can enforce a cooldown instead of instantly re-entering the same churned symbol,
        and feed the consecutive-loss auto-entry halt."""
        try:
            open_now = {}
            for p in await self.engine.positions() or []:
                if p.get("positionId") and p.get("symbol"):
                    try:
                        pnl = float(p.get("unrealizedPNL") or 0) + float(p.get("realizedPNL") or 0)
                    except (TypeError, ValueError):
                        pnl = None
                    open_now.setdefault(str(p["symbol"]).upper(), {"pid": str(p["positionId"]), "pnl": pnl})
        except Exception:
            return
        for sym, seen in list(self._seen_positions.items()):
            if (open_now.get(sym) or {}).get("pid") != seen["pid"]:
                self._last_close[sym] = time.time()
                # A fresh signal must be confirmed again after a close — no fixed time cooldown, so a
                # genuine durable setup can re-enter immediately, while a wick spike cannot churn.
                self._pending.pop(sym, None)
                net = await self._close_net_pnl(sym, seen["pid"], seen.get("pnl"))
                if self._record_close(net):
                    halt_min = float(cfg_f("SCANNER_LOSS_HALT_SEC")) / 60
                    await self.broadcast(
                        f"🛑 {sym} closed at a loss — {self._loss_streak} consecutive losses. "
                        f"Scanner auto-entry paused for {halt_min:g} min (SCANNER_LOSS_HALT_SEC), then resumes.")
        self._seen_positions = open_now

    async def tick(self) -> list[dict]:
        await self._watch_closes()
        out = []
        for sym in [s.strip().upper() for s in cfg("SCANNER_SYMBOLS").split(",") if s.strip()]:
            try:
                res = await self.analyse(sym)
                ok, wait = self.persistence(sym, res["gate"])
                if ok and res["gate"]["ok"]:
                    res["entry"] = await self.enter(sym, res)
                else:
                    res["entry"] = {"ok": False, "skipped": wait}
                out.append(res)
            except Exception as e:
                log.exception("scanner %s", sym)
                out.append({"symbol": sym, "error": str(e)})
        if time.time() - self._last_report >= cfg_f("SCANNER_REPORT_SEC"):
            self._last_report = time.time()
            await self.broadcast(self.report(out))
        return out

    async def enter(self, symbol: str, res: dict) -> dict:
        g = res["gate"]
        positions = await self.engine.positions()
        if len(positions) >= int(cfg_f("SCANNER_MAX_POSITIONS")):
            return {"ok": False, "skipped": f"{len(positions)} position(s) open (max {int(cfg_f('SCANNER_MAX_POSITIONS'))})"}
        if time.time() - self._last_entry.get(symbol, 0) < 30:   # never fire twice on the same tick burst
            return {"ok": False, "skipped": "entry sent less than 30 s ago"}
        cd = cfg_f("SCANNER_COOLDOWN_SEC")
        if cd > 0 and time.time() - self._last_close.get(symbol, 0) < cd:
            return {"ok": False, "skipped": f"cooldown after last close on {symbol} ({cd:g}s)"}
        if time.time() < self._halt_until:
            return {"ok": False, "skipped": (f"paused after {self._loss_streak} consecutive losses until "
                                             f"{time.strftime('%H:%M:%S', time.localtime(self._halt_until))} (loss-streak halt)")}
        lev_req = int(cfg_f("SCANNER_LEVERAGE"))
        price = float(await self.engine.last_price(symbol))
        ok_q, why_q = await self.entry_quality(symbol, g["direction"], res, price)
        if not ok_q:
            return {"ok": False, "skipped": why_q}
        tfs = res["timeframes"]
        mid_tf = tfs[sorted(tfs, key=lambda k: _iv_sec(k))[len(tfs) // 2]] if tfs else {}
        acct = await self.engine.account()
        avail = max(0.0, float(acct.get("available") or 0))
        rules = await self.engine.symbols.get(symbol)
        min_lev = int(getattr(rules, "min_leverage", 1) or 1)
        max_lev = int(getattr(rules, "max_leverage", lev_req) or lev_req)
        lev = max(min_lev, min(lev_req, max_lev))
        # Size with the symbol's real max leverage and leave room for the opening fee; 96% margin
        # on a 40x request clamped to 25x used to fail with 20003 Insufficient balance.
        fee_rate = 0.0008
        max_pct = 99.5 / (1.0 + lev * fee_rate)
        max_margin = avail * max_pct / 100.0
        pct = cfg_f("SCANNER_MARGIN_PCT")
        if pct > 0:
            margin = min(avail * pct / 100.0, max_margin)
        else:
            margin = min(cfg_f("SCANNER_MARGIN_USDT"), max_margin)
        min_margin = float(rules.min_trade_volume) * price / lev
        if margin < min_margin:
            if min_margin <= max_margin:
                margin = min(min_margin * 1.01, max_margin)
            else:
                msg = (f"⚠️ {symbol} {g['direction']} signal ({g['confidence']}%) but balance is too small: available "
                       f"{avail:.4f} USDT, safe margin {max_margin:.4f} USDT at {lev}x, exchange minimum needs "
                       f"{min_margin:.4f} USDT margin.")
                await self.broadcast(msg)
                return {"ok": False, "skipped": msg}
        mmr = 0.005
        try:
            est = await self.engine.estimate_liquidation(symbol=symbol, side=g["direction"], entry=price,
                                                         leverage=lev, qty=margin * lev / price)
            mmr = float(est.get("maintenance_margin_rate") or mmr)
        except Exception:
            pass
        lv = levels(g["direction"], price, mid_tf, g["confidence"], cfg_f("SCANNER_MIN_CONF"), lev, mmr=mmr)
        trig = "MARK_PRICE" if cfg("SCANNER_TPSL_TRIGGER").upper().startswith("MARK") else "LAST_PRICE"
        self._last_entry[symbol] = time.time()
        try:
            r = await self.engine.open_position(symbol=symbol, side=g["direction"], order_type="MARKET", margin_usdt=margin,
                                                leverage=lev, margin_mode=cfg("SCANNER_MARGIN_MODE"),
                                                take_profit=lv["take_profit"], stop_loss=lv["stop_loss"],
                                                tp_stop_type=trig, sl_stop_type=trig)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            await self.broadcast(f"⛔ {symbol} {g['direction']} signal ({g['confidence']}%) passed, order failed: {msg}")
            return {"ok": False, "skipped": f"order failed: {msg}"}
        if not r.get("ok"):
            why = "; ".join(r.get("violations") or r.get("problems") or [str(r.get("error") or r)])
            hint = (" — send /risk 0 to turn the cap off, or /risk <percent> (e.g. /risk 96)"
                    if r.get("stage") == "risk" and "Loss at SL" in why else "")
            await self.broadcast(f"⛔ {symbol} {g['direction']} signal ({g['confidence']}%) passed, order NOT placed: {why}{hint}")
            return r
        liq = None
        p = None
        try:
            p = await self.engine.find_position(symbol, side=g["direction"])
            liq = p and (p.get("liqPrice") or p.get("liquidationPrice"))
        except Exception:
            pass
        # VERIFY the stop actually exists on the exchange. Entry-attached TP/SL usually lands, but
        # "usually" is how a position ends up naked. If there is no stop, place it now; if it still
        # cannot be placed, close the position — never leave a scanner trade without a stop.
        if p and p.get("positionId") and getattr(self.engine, "current_stop", None) is not None:
            try:
                cur = await self.engine.current_stop(symbol, p["positionId"], g["direction"] == "LONG")
                if cur is None:
                    await self.engine.set_tpsl(symbol=symbol, side=g["direction"], position_id=p["positionId"],
                                               stop_loss=round(lv["stop_loss"], 8), sl_stop_type=trig)
                    cur = await self.engine.current_stop(symbol, p["positionId"], g["direction"] == "LONG")
                if cur is None:
                    await self.broadcast(f"🚨 {symbol} opened WITHOUT a stop-loss on the exchange — closing it now.")
                    await self.engine.close_position(symbol=symbol, position_id=p["positionId"])
                    return {"ok": False, "skipped": "no stop-loss could be verified on exchange; position closed"}
            except Exception:
                log.exception("stop verify %s", symbol)
        # HARD GUARD: the real liquidation price wins over the estimate (fees/funding move it closer).
        # If the placed SL sits at/behind it, pull the SL inside (80% of the entry->liq distance).
        if liq and p:
            try:
                liq_f, entry_f = float(liq), float(p.get("avgOpenPrice") or price)
                long = g["direction"] == "LONG"
                bad = (lv["stop_loss"] <= liq_f) if long else (lv["stop_loss"] >= liq_f)
                if bad:
                    safe = entry_f - 0.8 * abs(entry_f - liq_f) if long else entry_f + 0.8 * abs(entry_f - liq_f)
                    await self.engine.set_tpsl(symbol=symbol, side=g["direction"], position_id=p.get("positionId"),
                                               stop_loss=round(safe, 8), sl_stop_type=trig)
                    lv["stop_loss"] = round(safe, 8)
                    lv["sl_pct"] = round(abs(entry_f - safe) / entry_f * 100, 3)
                    await self.broadcast(f"🛡 {symbol} SL was outside liquidation ({liq_f:g}) → moved inside to {safe:g}")
            except Exception:
                log.exception("liq guard %s", symbol)
        await self.broadcast(
            f"🚀 ENTRY {symbol} {g['direction']} {lev}x {cfg('SCANNER_MARGIN_MODE').upper()}\n"
            f"Price ~{price:g} | qty {r.get('qty')} | margin ~{margin:.4f} USDT\n"
            f"TP {r.get('take_profit')} (+{lv['tp_pct']}%) | SL {r.get('stop_loss')} (-{lv['sl_pct']}%) | R:R {lv['rr']}\n"
            f"Liquidation {liq or 'n/a'} | confidence {g['confidence']}%")
        return r

    def report(self, results: list[dict]) -> str:
        lines = ["📊 Scanner report"]
        for res in results:
            if res.get("error"):
                lines.append(f"{res['symbol']}: error {res['error']}")
                continue
            g = res["gate"]
            tf = " | ".join(f"{iv} {t.get('direction') or '-'} {t.get('agree', 0)}/5 {t.get('confidence', 0):g}%"
                            for iv, t in res["timeframes"].items())
            lines.append(f"{res['symbol']} ~{_price(res)}: {tf} | avg {g['confidence']}%")
            if res.get("entry"):
                e = res["entry"]
                lines.append("→ ENTERED" if e.get("ok") else f"→ signal, no entry: {e.get('skipped') or 'see alert'}")
            else:
                lines.append("→ waiting: " + ("; ".join(g["reasons"]) or "-"))
        return "\n".join(lines)


def _price(res: dict):
    for t in res["timeframes"].values():
        if t.get("price"):
            return f"{t['price']:g}"
    return "?"


def _iv_sec(iv: str) -> int:
    n = int("".join(ch for ch in iv if ch.isdigit()) or 1)
    u = iv[-1].lower()
    return n * {"m": 60, "h": 3600, "d": 86400, "w": 604800}.get(u, 60) if iv[-1] != "M" else n * 2592000
