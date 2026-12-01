"""Slow-Slope Scalp: a bars-replay/v1 trading bot for the cbBTC 1-minute race.

The bot speaks agent-fun/bars-replay/v1: it reads a hello line, then one batch
per closed 1-minute bar, and answers every batch with exactly one reply line
carrying its orders for that bar. Orders decided on a bar fill at the next
bar's open, so every decision here uses only bars already seen.

Strategy, in two layers:

* Core position. A slow trend filter (EMA34 above EMA120, the EMA120 slope
  over 60 bars non-negative, 30-bar momentum non-negative) plus a dip entry
  (close at or below EMA34) opens a full-size long. Exits are measured from
  the position's real cost basis (fees included): a hard stop at -80 bps, a
  70 bps trailing stop once the trade is at least +10 bps, a trend-flip exit
  once it is at least +20 bps, and a 500-bar timeout. The bot is long only;
  cash is the defensive position.
* Pace layer. The race ranks only bots with at least 20 filled orders, so
  the bot keeps a fill pace: after 9 bars without a fill it either buys a
  minimum-size probe (when flat, preferably on a dip under EMA13) or trims
  a minimum-size tranche off an open core position on a rip and buys it
  back on a dip. Probes exit at +11 bps, -20 bps, or after 8 bars. The
  pace layer trades the minimum size, so its cost stays near the fee floor.

Everything is deterministic: no clock, no environment, no randomness, no
files, no network. Amounts are integer quote units, as the protocol wants.
"""

import json
import sys

# Core trend parameters (bars, basis points).
WARM = 110            # bars of history before the core may open
EMA_FAST = 34
EMA_SLOW = 120
EMA_MICRO = 13
SLOPE_BARS = 60
SLOPE_MIN_BPS = 1.0
MOM_BARS = 30
MOM_MIN_BPS = 0.0
DIP_MAX_BPS = 0.0     # close must be at or below EMA_FAST to enter

# Core exit parameters (basis points from the fee-inclusive cost basis).
STOP_BPS = 80.0
TRAIL_BPS = 70.0
TRAIL_MIN_BPS = 10.0
FLIP_MIN_BPS = 20.0
MIN_HOLD = 8
TIMEOUT_BARS = 500
COOLDOWN = 6

# Pace layer parameters.
PACE_GAP = 9          # bars without a fill before the pace layer acts
PROBE_DIP_BPS = 4.0   # prefer probes when the close is under EMA_MICRO
PROBE_TP_BPS = 11.0
PROBE_SL_BPS = 20.0
PROBE_HOLD = 8
PROBE_USDC = 105      # just above the 100 USDC minimum notional
MICRO_RIP_BPS = 3.0   # trim a tranche when the close rips over EMA_MICRO
MICRO_DIP_BPS = 2.0   # buy the tranche back at or under this deviation
MICRO_BACK_BARS = 4
MICRO_USDC = 105

MAX_SLIPPAGE_BPS = 400
FIRST_PROBE_BAR = 18


class Bot:
    """State for one run: hello facts, bar history, and the position book."""

    def __init__(self, hello):
        self.hello = hello
        symbols = hello["symbols"]
        chosen = symbols[0]
        for entry in symbols:
            if entry["symbol"] == "CBBTC":
                chosen = entry
                break
        self.symbol = chosen["symbol"]
        self.price_scale = int(chosen["price_scale"])
        self.qty_scale = int(chosen["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))

        self.closes = []            # float closes, oldest first
        self.ema_fast = None
        self.ema_slow = None
        self.ema_micro = None
        self.slow_history = []      # EMA_SLOW value per bar, for the slope

        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.pos_qty = 0
        self.pos_cost = 0

        self.entry_bar = None       # bar where the open position filled
        self.peak_close = None      # highest close since entry
        self.probe = False          # the open position is a pace probe
        self.cool_until = -1
        self.last_fill_bar = -1000000
        self.micro_out = False      # a tranche was trimmed and not yet back
        self.micro_bar = -1000000
        self.pending = None         # (kind, client_id) awaiting its fill
        self.next_client = 1

    # -- market data -----------------------------------------------------

    def on_bar(self, bar):
        close = int(bar["c"]) / (10 ** self.price_scale)
        self.closes.append(close)
        self.ema_fast = self._ema(self.ema_fast, close, EMA_FAST)
        self.ema_slow = self._ema(self.ema_slow, close, EMA_SLOW)
        self.ema_micro = self._ema(self.ema_micro, close, EMA_MICRO)
        self.slow_history.append(self.ema_slow)
        return close

    @staticmethod
    def _ema(prev, value, span):
        if prev is None:
            return value
        alpha = 2.0 / (span + 1)
        return alpha * value + (1.0 - alpha) * prev

    def close(self):
        return self.closes[-1] if self.closes else None

    def close_int(self):
        # The latest close back at the symbol's integer price scale.
        return int(round(self.close() * (10 ** self.price_scale)))

    # -- account ---------------------------------------------------------

    def on_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.pos_qty = 0
        self.pos_cost = 0
        for pos in account["positions"]:
            if pos["symbol"] == self.symbol:
                self.pos_qty = int(pos["qty"])
                self.pos_cost = int(pos["cost_quote_units"])

    def position_value(self):
        """Open position valued at the latest close, in quote units."""
        if self.pos_qty <= 0 or not self.closes:
            return 0
        return (self.pos_qty * self.close_int() * (10 ** self.quote_scale)
                // (10 ** (self.qty_scale + self.price_scale)))

    def basis_bps(self):
        """Open position return in bps against its fee-inclusive cost."""
        if self.pos_qty <= 0 or self.pos_cost <= 0 or not self.closes:
            return 0.0
        value = self.position_value()
        return (value / self.pos_cost - 1.0) * 10000.0

    def weight_room(self):
        room = self.max_weight_bps * self.equity // 10000 - self.position_value()
        return room if room > 0 else 0

    # -- fills -----------------------------------------------------------

    def on_fills(self, fills, seq):
        """Fold this batch's fills in and settle the pending order."""
        if self.pending is None:
            return
        kind, client_id = self.pending
        self.pending = None
        filled = False
        for fill in fills:
            if fill.get("client_id") == client_id and fill.get("status") == "filled":
                filled = True
                # The fill lands at this batch's bar; fill_bar itself is a
                # millisecond timestamp, not a bar index, so pace gaps are
                # measured in batch seq units.
                self.last_fill_bar = seq
        if not filled:
            return
        if kind in ("core", "probe"):
            self.entry_bar = seq
            self.peak_close = self.close()
            self.probe = kind == "probe"
        elif kind == "micro_sell":
            self.micro_out = True
            self.micro_bar = seq
        elif kind == "micro_buy":
            self.micro_out = False
        elif kind == "exit":
            self.entry_bar = None
            self.peak_close = None
            self.probe = False
            self.micro_out = False
            self.cool_until = seq + COOLDOWN

    # -- orders ----------------------------------------------------------

    def _client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def buy_order(self, amount, kind):
        amount = int(amount)
        if amount < self.min_notional or amount > self.cash:
            return None
        if amount > self.weight_room() and self.pos_qty > 0:
            amount = self.weight_room()
            if amount < self.min_notional:
                return None
        cid = self._client_id()
        self.pending = (kind, cid)
        return {"side": "buy", "client_id": cid, "symbol": self.symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, qty, kind):
        qty = int(qty)
        if qty <= 0 or self.pos_qty <= 0:
            return None
        if qty > self.pos_qty:
            qty = self.pos_qty
        cid = self._client_id()
        self.pending = (kind, cid)
        return {"side": "sell", "client_id": cid, "symbol": self.symbol,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def tranche_qty(self, usdc):
        """Quantity worth about `usdc` at the latest close (integer units)."""
        close_i = self.close_int()
        if close_i <= 0:
            return 0
        return (usdc * (10 ** (self.qty_scale + self.price_scale))) // close_i

    # -- decisions -------------------------------------------------------

    def decide(self, seq):
        """Orders for this batch: [] or one order, decided on this bar."""
        if seq < self.warmup_bars or not self.closes:
            return []
        close = self.close()
        if self.pos_qty > 0:
            return self._decide_holding(seq, close)
        return self._decide_flat(seq, close)

    def _decide_holding(self, seq, close):
        if self.entry_bar is None:
            self.entry_bar = seq
            self.peak_close = close
        if self.peak_close is None or close > self.peak_close:
            self.peak_close = close
        held = seq - self.entry_bar
        pnl = self.basis_bps()

        if self.probe:
            if pnl >= PROBE_TP_BPS or pnl <= -PROBE_SL_BPS or held >= PROBE_HOLD:
                order = self.sell_order(self.pos_qty, "exit")
                return [order] if order else []
            return []

        trail = (close / self.peak_close - 1.0) * 10000.0
        if pnl <= -STOP_BPS:
            order = self.sell_order(self.pos_qty, "exit")
            return [order] if order else []
        if held >= MIN_HOLD and trail <= -TRAIL_BPS and pnl > TRAIL_MIN_BPS:
            order = self.sell_order(self.pos_qty, "exit")
            return [order] if order else []
        if held >= MIN_HOLD and self.ema_fast < self.ema_slow and pnl > FLIP_MIN_BPS:
            order = self.sell_order(self.pos_qty, "exit")
            return [order] if order else []
        if held >= TIMEOUT_BARS:
            order = self.sell_order(self.pos_qty, "exit")
            return [order] if order else []

        # Pace layer while the core position rides: trim a tranche on a
        # rip, buy it back on a dip, so fills keep arriving.
        gap = seq - self.last_fill_bar
        deviation = (close / self.ema_micro - 1.0) * 10000.0
        if self.micro_out:
            if seq - self.micro_bar >= MICRO_BACK_BARS and deviation <= MICRO_DIP_BPS:
                amount = min(self.cash, MICRO_USDC * (10 ** self.quote_scale))
                order = self.buy_order(amount, "micro_buy")
                return [order] if order else []
            return []
        if self.position_value() >= 220 * (10 ** self.quote_scale):
            if gap >= PACE_GAP and deviation >= MICRO_RIP_BPS:
                order = self.sell_order(self.tranche_qty(MICRO_USDC), "micro_sell")
                return [order] if order else []
            if gap >= PACE_GAP + 5:
                order = self.sell_order(self.tranche_qty(MICRO_USDC), "micro_sell")
                return [order] if order else []
        return []

    def _decide_flat(self, seq, close):
        if seq < FIRST_PROBE_BAR:
            return []
        bars_seen = len(self.closes)

        # Core entry: slow uptrend, non-negative slope and momentum, and
        # the close at or below the fast EMA (buy the dip, not the rip).
        if bars_seen > WARM and seq > self.cool_until:
            slope_bars = min(SLOPE_BARS, bars_seen - 1)
            slope = 0.0
            if slope_bars > 0:
                slope = (self.slow_history[-1] / self.slow_history[-1 - slope_bars]
                         - 1.0) * 10000.0
            momentum = 0.0
            if bars_seen > MOM_BARS:
                momentum = (close / self.closes[-1 - MOM_BARS] - 1.0) * 10000.0
            dip = (close / self.ema_fast - 1.0) * 10000.0
            if (self.ema_fast > self.ema_slow and slope >= SLOPE_MIN_BPS
                    and dip <= DIP_MAX_BPS and momentum >= MOM_MIN_BPS):
                amount = min(self.cash, self.weight_room())
                order = self.buy_order(amount, "core")
                return [order] if order else []

        # Pace probe: minimum size, preferably bought on a dip.
        gap = seq - self.last_fill_bar
        deviation = (close / self.ema_micro - 1.0) * 10000.0
        if gap >= PACE_GAP and (deviation <= PROBE_DIP_BPS or gap >= PACE_GAP + 5):
            amount = min(self.cash, PROBE_USDC * (10 ** self.quote_scale))
            order = self.buy_order(amount, "probe")
            return [order] if order else []
        return []


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            seq = int(msg["seq"])
            try:
                for bar in msg["bars"]:
                    if bar.get("symbol") == bot.symbol:
                        bot.on_bar(bar)
                bot.on_account(msg["account"])
                bot.on_fills(msg.get("fills", []), seq)
                orders = bot.decide(seq)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": seq, "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
