"""Risk guard rails. They never just say no: every violation comes back with a concrete adjusted plan.

Entry discipline (added): an order is also blocked when price is already extended (chasing), and a symbol
is put on cool-down after a losing close so the agent can't flip straight back into the same mess.
"""
from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal

from ..config import Settings


# True while the agent is handling a scheduled task (autonomous). Set by the agent, read by the engine.
AUTONOMOUS: ContextVar[bool] = ContextVar("autonomous", default=False)


@dataclass
class RiskVerdict:
    ok: bool
    warnings: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    adjusted: dict = field(default_factory=dict)  # a compliant version of the same trade

    def to_dict(self):
        return {"ok": self.ok, "warnings": self.warnings, "violations": self.violations, "adjusted_plan": self.adjusted}


class RiskManager:
    def __init__(self, settings: Settings):
        self.s = settings
        self.kill_switch = False
        self._day = time.strftime("%Y-%m-%d")
        self.realized_today = Decimal(0)
        self._clock = time.time                      # replaced in tests
        self._last_loss_at: dict[str, float] = {}     # symbol -> time of last losing close
        self._consec_losses: dict[str, int] = {}      # symbol -> losing closes in a row
        self._paused_until: dict[str, float] = {}     # symbol -> time the pause ends
        self._last_exit: dict[str, float] = {}        # symbol -> time of ANY close (win or loss)

    # ------------------------------------------------------------------ bookkeeping
    def record_realized(self, pnl: Decimal):
        today = time.strftime("%Y-%m-%d")
        if today != self._day:
            self._day, self.realized_today = today, Decimal(0)
        self.realized_today += pnl

    def mark_exit(self, symbol: str, now: float | None = None):
        """Any close starts the re-entry cool-down, win or loss. Called by close_position right away and by the
        position CLOSE event, so a close followed by an immediate re-open in the same turn is refused."""
        self._last_exit[symbol.upper()] = self._clock() if now is None else now

    def record_close(self, symbol: str, realized: Decimal, now: float | None = None):
        """Call once per closed position (from the position WebSocket CLOSE event). Feeds the daily loss limit
        and the per-symbol loss cool-down. Before this was wired, RISK_DAILY_LOSS_LIMIT never triggered."""
        now = self._clock() if now is None else now
        self.record_realized(realized)
        self.mark_exit(symbol, now)
        sym = symbol.upper()
        if realized < 0:
            self._last_loss_at[sym] = now
            n = self._consec_losses.get(sym, 0) + 1
            if self.s.max_consec_losses and n >= self.s.max_consec_losses:
                self._paused_until[sym] = now + self.s.loss_pause_min * 60
                n = 0
            self._consec_losses[sym] = n
        else:
            self._consec_losses[sym] = 0

    # ------------------------------------------------------------------ checks
    def check_open(self, *, symbol: str, qty: Decimal, price: Decimal, leverage: int, stop_loss: Decimal | None,
                   equity: Decimal | None, side: str, entry: dict | None = None, flip: bool = False,
                   guarded: bool = True) -> RiskVerdict:
        """guarded=False (your own manual action): cool-down and don't-chase become warnings, not blocks.
        Kill switch, leverage, size and daily loss limit always block.
        flip=True: reverse_position already vetted cool-down and entry BEFORE it closed the position, so the
        re-open is not refused by the close it just made."""
        v = RiskVerdict(ok=True)
        adj: dict = {}
        if self.kill_switch:
            v.violations.append("Kill switch is ON (new positions paused). Say 'disable kill switch' to resume.")
        if self.s.symbol_allowlist and symbol not in self.s.symbol_allowlist:
            v.violations.append(f"{symbol} is not in RISK_SYMBOL_ALLOWLIST {self.s.symbol_allowlist}.")
        if leverage > self.s.max_leverage:
            v.violations.append(f"Leverage {leverage}x > RISK_MAX_LEVERAGE {self.s.max_leverage}x.")
            adj["leverage"] = self.s.max_leverage
        notional = qty * price
        if self.s.max_position_notional and notional > Decimal(str(self.s.max_position_notional)):
            v.violations.append(f"Notional {notional:.2f} > RISK_MAX_POSITION_NOTIONAL {self.s.max_position_notional}.")
            adj["qty"] = str((Decimal(str(self.s.max_position_notional)) / price))
        if self.s.require_stop_loss and stop_loss is None:
            v.violations.append("RISK_REQUIRE_STOP_LOSS is on and no stop loss was given.")
            adj["needs_stop_loss"] = True
        if stop_loss is not None and equity and self.s.max_risk_per_trade_pct:
            loss = abs(price - stop_loss) * qty
            cap = equity * Decimal(str(self.s.max_risk_per_trade_pct)) / 100
            if loss > cap:
                v.violations.append(f"Loss at SL {loss:.2f} > {self.s.max_risk_per_trade_pct}% of equity ({cap:.2f}).")
                adj["qty"] = str(cap / abs(price - stop_loss))
        if self.s.daily_loss_limit and self.realized_today <= -Decimal(str(self.s.daily_loss_limit)):
            v.violations.append(f"Daily loss limit {self.s.daily_loss_limit} reached ({self.realized_today:.2f}).")
        if not flip:
            soft = self._cooldown_violations(symbol, adj) + self._entry_violations(side, entry, adj)
            if guarded:
                v.violations += soft
            else:
                v.warnings += [f"Not blocked (your manual action): {x}" for x in soft]
        if stop_loss is None:
            v.warnings.append("No stop loss on this trade.")
        if leverage >= 25:
            v.warnings.append(f"High leverage {leverage}x: a {100 / leverage:.2f}% move against you wipes the initial margin.")
        v.ok = not v.violations
        if v.violations:
            adj["action"] = "WAIT"  # the agent presents this as 'wait', not as a refusal
        v.adjusted = adj
        return v

    def check_entry_only(self, *, symbol: str, side: str, entry: dict | None, guarded: bool = True) -> RiskVerdict:
        """Cool-down + don't-chase only, for order types that don't go through check_open (ladders, reverse)."""
        adj: dict = {}
        v = RiskVerdict(ok=True)
        soft = self._cooldown_violations(symbol, adj) + self._entry_violations(side, entry, adj)
        if guarded:
            v.violations = soft
        else:
            v.warnings = [f"Not blocked (your manual action): {x}" for x in soft]
        v.ok = not v.violations
        if v.violations:
            adj["action"] = "WAIT"
        v.adjusted = adj
        return v

    def _cooldown_violations(self, symbol: str, adj: dict) -> list[str]:
        sym, now, out = symbol.upper(), self._clock(), []
        paused = self._paused_until.get(sym, 0)
        if paused > now:
            mins = (paused - now) / 60
            out.append(f"{symbol} is paused for {mins:.0f} more min after repeated losses. "
                       f"This is a cool-off, not a new signal: wait it out or let the user override with skip_risk=true.")
            adj["wait_minutes"] = round(mins)
            return out
        last = self._last_loss_at.get(sym)
        if self.s.loss_cooldown_min and last is not None and now - last < self.s.loss_cooldown_min * 60:
            mins = (last + self.s.loss_cooldown_min * 60 - now) / 60
            out.append(f"{symbol} closed at a loss {(now - last) / 60:.0f} min ago. Cool-down: no new entry on this symbol "
                       f"(either side) for {mins:.0f} more min.")
            adj["wait_minutes"] = round(mins)
            return out
        exited = self._last_exit.get(sym)
        if self.s.reentry_cooldown_min and exited is not None and now - exited < self.s.reentry_cooldown_min * 60:
            mins = (exited + self.s.reentry_cooldown_min * 60 - now) / 60
            out.append(f"{symbol} was closed {(now - exited) / 60:.0f} min ago. Re-entry cool-down: no new entry on this "
                       f"symbol for {mins:.0f} more min. Patience is the rule: wait for a new setup after it, don't re-open at once.")
            adj["wait_minutes"] = round(mins)
        return out

    def _entry_violations(self, side: str, entry: dict | None, adj: dict) -> list[str]:
        """Don't chase. `entry` is {interval: indicators.entry_context(...)} computed right before the order.
        One line per rule, listing the timeframes that tripped it (keeps the message short on a phone)."""
        if not self.s.entry_guard or entry is None:
            return []
        is_long = str(side).upper() in ("LONG", "BUY")
        out: list[str] = []
        hits: dict[str, list[str]] = {}
        for iv, ctx in entry.items():
            if ctx.get("error"):
                out.append(f"Could not read {iv} candles, so the entry context is unknown. Retry in a moment, "
                           f"or pass skip_risk=true if the user accepts entering blind.")
                continue
            rsi, ext, mv, lb = ctx.get("rsi14"), ctx.get("ext_atr"), ctx.get("move_pct_lookback"), ctx.get("lookback_bars")
            if is_long:
                if rsi is not None and rsi > self.s.max_rsi_long:
                    hits.setdefault("rsi", []).append(f"{iv} RSI {rsi}")
                if ext is not None and ext > self.s.max_extension_atr:
                    hits.setdefault("ext", []).append(f"{iv} {ext} ATR above EMA20")
                if mv is not None and mv > self.s.max_recent_move_pct:
                    hits.setdefault("move", []).append(f"{iv} +{mv}% in {lb} bars")
            else:
                if rsi is not None and rsi < self.s.min_rsi_short:
                    hits.setdefault("rsi", []).append(f"{iv} RSI {rsi}")
                if ext is not None and ext < -self.s.max_extension_atr:
                    hits.setdefault("ext", []).append(f"{iv} {abs(ext)} ATR below EMA20")
                if mv is not None and mv < -self.s.max_recent_move_pct:
                    hits.setdefault("move", []).append(f"{iv} {mv}% in {lb} bars")
        if is_long:
            texts = {
                "rsi": f"RSI overbought (> {self.s.max_rsi_long:g}): {', '.join(hits.get('rsi', []))}. A long now chases the move. WAIT for RSI to cool or a pullback.",
                "ext": f"Price extended (limit {self.s.max_extension_atr:g} ATR from EMA20): {', '.join(hits.get('ext', []))}. WAIT for a pullback toward EMA20.",
                "move": f"Fast move already done (limit {self.s.max_recent_move_pct:g}%): {', '.join(hits.get('move', []))}. WAIT for consolidation.",
            }
        else:
            texts = {
                "rsi": f"RSI oversold (< {self.s.min_rsi_short:g}): {', '.join(hits.get('rsi', []))}. A short now chases the move. WAIT for a bounce or a lower high.",
                "ext": f"Price extended (limit {self.s.max_extension_atr:g} ATR from EMA20): {', '.join(hits.get('ext', []))}. WAIT for a bounce toward EMA20.",
                "move": f"Fast move already done (limit -{self.s.max_recent_move_pct:g}%): {', '.join(hits.get('move', []))}. WAIT for consolidation.",
            }
        for key in ("rsi", "ext", "move"):
            if key in hits:
                out.append(texts[key])
        if out:
            adj["entry_context"] = entry
        return out

    def status(self) -> dict:
        return {"kill_switch": self.kill_switch, "max_leverage": self.s.max_leverage,
                "max_position_notional": self.s.max_position_notional, "max_risk_per_trade_pct": self.s.max_risk_per_trade_pct,
                "daily_loss_limit": self.s.daily_loss_limit, "realized_today": str(self.realized_today),
                "require_stop_loss": self.s.require_stop_loss, "symbol_allowlist": self.s.symbol_allowlist,
                "entry_guard": self.s.entry_guard, "max_rsi_long": self.s.max_rsi_long, "min_rsi_short": self.s.min_rsi_short,
                "max_extension_atr": self.s.max_extension_atr, "max_recent_move_pct": self.s.max_recent_move_pct,
                "loss_cooldown_min": self.s.loss_cooldown_min, "max_consec_losses": self.s.max_consec_losses,
                "loss_pause_min": self.s.loss_pause_min, "reentry_cooldown_min": self.s.reentry_cooldown_min,
                "paused_symbols": sorted(s for s, t in self._paused_until.items() if t > self._clock())}
