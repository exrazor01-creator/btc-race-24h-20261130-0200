"""BTC trend + scalp bot for make.fun's btc-race-24h-20261130-0200 bounty.

Speaks agent-fun/bars-replay/v1 (one JSON bar per minute on stdin, one reply
with orders on stdout) through the kit's Python shim, vendored unchanged under
vendor/. Pure standard library, fully deterministic: integer math only, no
wall clock, no randomness, no environment reads.

Strategy -- slow-trend core + micro-churn sleeve
------------------------------------------------
The dev window's 1-minute cbBTC/USDC returns are near-white-noise (lag-1
autocorrelation ~0.05, 35% of bars exactly flat), so no 1-minute timing rule
can beat the ~15 bps round-trip cost. The money is in the multi-hour swings
(the dev window holds a -168 bps crash block, a +156 bps rally block and a
-97 bps fade block, on +15 bps of total drift), so the CORE follows a slow
trend: it is fully long while the close sits above its 120-bar moving
average and fully in cash while it sits below, with 30 bps of hysteresis so
a flat, noisy stretch does not whipsaw it in and out. The core trades only
on trend-state transitions, a handful of times per day.

The bot buys its $1,000 scaled in as ten $100 tranches over the first ten
bars (ten small buys pay ~$0.76 of impact in total, against ~$2.17 for one
$1,000 buy), and it churns a $102 SLEEVE for trade frequency: it sells $102
of the position when the close sits at least B bps above its 3-bar moving
average and buys it back when the close sits at least B bps below it, or
after 10 bars at the latest, so a round trip can never stall in a trend.
B = 1.0 x sigma20 (std dev of the last 20 one-bar returns, bps), clamped to
[7, 20] bps. Each leg is re-sent every bar until its fill lands (the
account, not hope, decides the phase), and a 3-bar cooldown follows every
completed round trip. The sleeve keeps trading while the core sits in cash.

Why $102 for the sleeve: a $100 sell nets ~$99.92 after fees, which is below
the $100 minimum buy notional, so the buy-back could never fire. $102 nets
~$101.94, safely above it.

Fill attribution: every order is sent with a client_id from
state.client_id(); the next batch's fills clear the pending flags, and the
sleeve phase flips are applied in a reconcile step that runs after the
cooldown check (a fill landing on a cooldown bar flips the phase only on the
first free bar). Everything is integer arithmetic on the bar closes the
harness sends, so two runs on the same data produce identical orders.
Bars are validated before they touch state: a bar missing its close (or
with a non-positive one) is skipped, so a malformed line can never crash
the bot or corrupt the averages.
"""
import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
QUOTE_UNIT = 1_000_000  # micro-USDC per USDC
MIN_NOTIONAL = 100 * QUOTE_UNIT

# Tuned parameters (swept on the 1,440-bar dev window; see README for the
# sweep summary and the trade-off between dev PnL and trade frequency).
DEFAULTS = {
    "entry_tranches": 10,
    "entry_usdc": 100,
    "sleeve_usdc": 102,
    "sleeve_ma": 3,
    "vol_bars": 20,
    "band_k_tenths": 10,
    "band_min_bps": 7,
    "band_max_bps": 20,
    "leg_max_bars": 10,
    "cooldown_bars": 3,
    "ret_filter": 0,
    "trend_ma": 120,
    "trend_h_bps": 30,
    "trend_mode": "full",   # 'full' (0/1 exposure) or 'half' (0.5/1)
    "max_slippage_bps": 100,
}


class Bot:
    def __init__(self, cfg=None):
        c = dict(DEFAULTS)
        if cfg:
            c.update(cfg)
        self.c = c
        self.closes = deque(maxlen=max(c["sleeve_ma"], c["trend_ma"], 1))
        self.close_sum = 0
        self.rets = deque(maxlen=c["vol_bars"])
        self.prev_close = None
        self.last_ret_bps = 0
        self.bar_idx = -1
        # entry (4h bot's cash-drop counting, verbatim semantics)
        self.entry_filled = 0
        self.entry_pending = False
        self.entry_cash_before = None
        # sleeve phase machine: in | selling | out | buying
        self.phase = "in"
        self.leg_start = 0
        self.leg_qty = None
        self.leg_cash = None
        self.sleeve_pending = None  # (client_id, kind)
        self.sleeve_sell_landed = False
        self.sleeve_buy_landed = False
        self.cool = 0
        # trend core
        self.trend_long = True
        self.core_pending = None  # (client_id, kind)
        self.pending = {}  # client_id -> (component, kind)

    # -- helpers ---------------------------------------------------------
    def _valid_bar(self, bar):
        """Validate one decoded bar dict before it touches any state.

        The wire is trusted in practice (the shim already rejects malformed
        lines), but a bar that lost its close -- or whose close is not a
        positive integer -- must never crash the bot or corrupt the moving
        averages: skip it and keep the previous state, exactly as if the
        bar had never arrived. Returns the close as an int, or None.
        """
        if not isinstance(bar, dict):
            return None
        if bar.get("symbol") != SYMBOL:
            return None
        try:
            close = int(bar["c"])
        except (KeyError, TypeError, ValueError):
            return None
        if close <= 0:
            return None
        return close

    def _qty_for(self, usd_units, close):
        return -(-usd_units * 10 ** 13 // (close * QUOTE_UNIT))

    def _sigma_bps(self):
        n = len(self.rets)
        if n < 5:
            return 6
        mean = sum(self.rets) // n
        var = sum((r - mean) * (r - mean) for r in self.rets) // n
        return math.isqrt(var) if var > 0 else 1

    def _band_bps(self):
        c = self.c
        band = c["band_k_tenths"] * self._sigma_bps() // 10
        return max(c["band_min_bps"], min(c["band_max_bps"], band))

    def _ma(self, n):
        if len(self.closes) < n:
            return None
        return sum(list(self.closes)[-n:]) // n

    def _send(self, state, side, symbol, amount_key, amount):
        cid = state.client_id()
        order = {"side": side, "symbol": symbol, amount_key: amount,
                 "max_slippage_bps": self.c["max_slippage_bps"], "client_id": cid}
        return cid, order

    def _apply_fills(self, batch):
        """Clear pending flags from the fills this batch reports. Phase flips
        are NOT done here: like the 4h bot (cooldown check before its
        account-based reconcile), they happen in _reconcile(), after the
        cooldown check, so a fill landing on a cooldown bar flips the phase
        only on the first free bar."""
        for f in batch.get("fills", []):
            cid = f.get("client_id")
            if cid not in self.pending:
                continue
            comp, kind = self.pending.pop(cid)
            if comp == "sleeve":
                self.sleeve_pending = None
                if f.get("status") == "filled":
                    if kind == "sell":
                        self.sleeve_sell_landed = True
                    else:
                        self.sleeve_buy_landed = True
            elif comp == "core":
                self.core_pending = None

    def _reconcile(self):
        """Sleeve phase flips from landed fills (deferred past cooldown)."""
        if self.phase == "selling" and self.sleeve_sell_landed:
            self.phase = "out"
            self.leg_start = self.bar_idx
            self.sleeve_sell_landed = False
        elif self.phase == "buying" and self.sleeve_buy_landed:
            self.phase = "in"
            self.leg_start = self.bar_idx
            self.cool = self.c["cooldown_bars"]
            self.sleeve_buy_landed = False

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        c = self.c
        self._apply_fills(batch)
        bars = [b for b in batch.get("bars", [])
                if isinstance(b, dict) and b.get("symbol") == SYMBOL]
        if not bars:
            return None
        close = self._valid_bar(bars[0])
        if close is None:
            # Malformed bar: skip it, keep state exactly as it was.
            return None
        self.bar_idx += 1

        if self.prev_close is not None:
            self.last_ret_bps = (close - self.prev_close) * 10_000 // self.prev_close
            self.rets.append(self.last_ret_bps)
        self.prev_close = close
        if len(self.closes) == self.closes.maxlen:
            self.close_sum -= self.closes[0]
        self.closes.append(close)
        self.close_sum += close

        if state.warming_up:
            return None

        cash = state.cash
        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        pos_val = state.value(SYMBOL, qty) if qty else 0
        sleeve = c["sleeve_usdc"] * QUOTE_UNIT
        orders = []

        def sleeve_qty_now():
            # qty currently designated as the sleeve slice (if phase in/selling)
            if self.phase in ("in", "selling"):
                return min(qty, self._qty_for(sleeve, close))
            return 0

        # -- entry: scaled tranches (4h bot's cash-drop counting) --------
        if self.entry_filled < c["entry_tranches"]:
            if self.entry_pending:
                if cash <= self.entry_cash_before - 90 * QUOTE_UNIT:
                    self.entry_filled += 1
                    if self.entry_filled >= c["entry_tranches"]:
                        self.leg_start = self.bar_idx
                self.entry_pending = False
            if self.entry_filled < c["entry_tranches"] and cash >= MIN_NOTIONAL:
                size = c["entry_usdc"] * QUOTE_UNIT
                if size > cash:
                    size = cash
                if size >= MIN_NOTIONAL:
                    self.entry_pending = True
                    self.entry_cash_before = cash
                    cid, o = self._send(state, "buy", SYMBOL, "notional_quote_units", size)
                    return [o]
            if self.entry_filled < c["entry_tranches"]:
                if cash < MIN_NOTIONAL:
                    # Cannot afford another tranche: abandon the entry and
                    # let the sleeve trade the position we already hold.
                    self.entry_filled = c["entry_tranches"]
                    self.leg_start = self.bar_idx
                else:
                    return None

        # -- cooldown (checked before the sleeve reconcile, as in 4h) ----
        if self.cool > 0:
            self.cool -= 1
            if not orders:
                return None
            return orders

        # -- sleeve reconcile (deferred phase flips) ---------------------
        self._reconcile()

        # -- trend core: trade only on state transitions -----------------
        if c["trend_ma"] > 0 and self.core_pending is None:
            tma = self._ma(c["trend_ma"])
            if tma is not None:
                h = c["trend_h_bps"]
                if self.trend_long and close * 10_000 <= tma * (10_000 - h):
                    self.trend_long = False
                elif not self.trend_long and close * 10_000 >= tma * (10_000 + h):
                    self.trend_long = True
                target_e = 1.0 if self.trend_long else (0.5 if c["trend_mode"] == "half" else 0.0)
                # desired core value = target_e * (equity - sleeve reserve)
                equity = state.equity
                core_target_val = int((equity - sleeve) * target_e)
                core_val = pos_val - state.value(SYMBOL, sleeve_qty_now())
                diff = core_val - core_target_val
                if diff > 50 * QUOTE_UNIT:
                    # sell the excess core (keep the sleeve slice)
                    sell_qty = self._qty_for(diff, close)
                    keep = sleeve_qty_now()
                    if sell_qty > qty - keep:
                        sell_qty = qty - keep
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        cid, o = self._send(state, "sell", SYMBOL, "qty", sell_qty)
                        self.pending[cid] = ("core", "sell")
                        self.core_pending = (cid, "sell")
                        orders.append(o)
                        qty -= sell_qty
                        pos_val -= state.value(SYMBOL, sell_qty)
                elif diff < -50 * QUOTE_UNIT:
                    # buy core back; reserve sleeve cash if the sleeve is out
                    reserve = sleeve if self.phase in ("out", "buying") else 0
                    size = min(-diff, cash - reserve)
                    if size >= MIN_NOTIONAL:
                        cid, o = self._send(state, "buy", SYMBOL, "notional_quote_units", size)
                        self.pending[cid] = ("core", "buy")
                        self.core_pending = (cid, "buy")
                        orders.append(o)
                        cash -= size
            # NOTE: cash above is the pre-trade cash for the sleeve's sizing below
            cash = state.cash - sum(o["notional_quote_units"] for o in orders if o["side"] == "buy")

        if len(self.closes) < c["sleeve_ma"]:
            return orders or None

        ma = self._ma(c["sleeve_ma"])
        z_bps = (close - ma) * 10_000 // ma
        band = self._band_bps()
        waited = self.bar_idx - self.leg_start
        rf = c["ret_filter"]

        if self.phase == "in":
            if ((z_bps >= band and (not rf or self.last_ret_bps >= 1)) or waited >= c["leg_max_bars"]):
                if qty > 0 and pos_val > sleeve:
                    sell_qty = self._qty_for(sleeve, close)
                    if sell_qty > qty:
                        sell_qty = qty
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        cid, o = self._send(state, "sell", SYMBOL, "qty", sell_qty)
                        self.pending[cid] = ("sleeve", "sell")
                        self.sleeve_pending = (cid, "sell")
                        self.phase = "selling"
                        self.leg_qty = qty
                        orders.append(o)
            return orders or None

        if self.phase == "selling":
            if self.sleeve_pending is None:
                # fill never landed (e.g. rejected): re-send
                if qty > 0 and pos_val > sleeve:
                    sell_qty = self._qty_for(sleeve, close)
                    if sell_qty > qty:
                        sell_qty = qty
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        cid, o = self._send(state, "sell", SYMBOL, "qty", sell_qty)
                        self.pending[cid] = ("sleeve", "sell")
                        self.sleeve_pending = (cid, "sell")
                        self.leg_qty = qty
                        orders.append(o)
            return orders or None

        if self.phase == "out":
            if ((z_bps <= -band and (not rf or self.last_ret_bps <= -1)) or waited >= c["leg_max_bars"]):
                size = sleeve if sleeve < cash else cash
                if size >= MIN_NOTIONAL:
                    cid, o = self._send(state, "buy", SYMBOL, "notional_quote_units", size)
                    self.pending[cid] = ("sleeve", "buy")
                    self.sleeve_pending = (cid, "buy")
                    self.phase = "buying"
                    self.leg_cash = cash
                    orders.append(o)
            return orders or None

        if self.phase == "buying":
            if self.sleeve_pending is None:
                size = sleeve if sleeve < cash else cash
                if size >= MIN_NOTIONAL:
                    cid, o = self._send(state, "buy", SYMBOL, "notional_quote_units", size)
                    self.pending[cid] = ("sleeve", "buy")
                    self.sleeve_pending = (cid, "buy")
                    self.leg_cash = cash
                    orders.append(o)
            return orders or None

        return orders or None


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
