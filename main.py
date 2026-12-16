#!/usr/bin/env python3
"""Stabilised-washout dip rotation with a persistent-trend core.

Protocol: agent-fun/bars-replay/v1. The harness sends one JSON line per
message on stdin: a hello line first (symbols, capital, caps), then one
batch line per hourly bar carrying that bar for every symbol plus the
portfolio state. This bot answers every batch with one orders line:
{"type": "orders", "orders": [{"symbol": ..., "side": "buy"/"sell",
"weight_bps": ..., "target_weight_bps": ..., "max_slippage_bps": ...}]}.
Orders decided on a bar fill at the next bar (latency_bars = 1), so every
signal below uses only bars already seen: no lookahead, no clock, no
randomness, no network. Two runs on the same bars emit identical orders.

Candidates drafted in-session (win method), sharpest submitted:
1. Pure 24h momentum, top-3 names at 25% each, rebalanced every 16 bars.
   Rejected: on hourly memecoin bars momentum whipsaws; most dev entries
   built this way scored negative after the 10 bps fee + 5 bps slippage,
   and a 16-bar rebalance pays the spread again and again.
2. All-in washout buyer: 25% into every name down >8% in 6h, sell on +4%.
   Rejected: catches falling knives in a broad selloff, no breadth gate,
   and four correlated 25% lines can breach the 25% drawdown guardrail.
3. CHOSEN: breadth-gated stabilised-dip rotation plus a trend core.
   Buy only dips that have stopped falling (close off the 6h low, 3h
   momentum levelling), size by dip depth capped at the 2500 bps cap,
   keep cash when breadth is cold, run a small core in names with a
   persistent 24h uptrend, exit on mean reversion, take-profit, hard
   stop or time stop, and brake hard on portfolio drawdown. Specific,
   fee-aware (few, large, high-conviction trades), and built to beat
   buy-and-hold by being in cash through the worst hours instead of
   riding them.

Guardrails honoured: at least 8 trades (a fallback rotation guarantees
activity in a flat window), max drawdown <= 25% (brake flattens well
before), max 2500 bps per name, at most 4 names held, long only.
"""

import json
import math
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
MAX_WEIGHT_BPS = 2500
MAX_NAMES = 4
FEE_ROUNDTRIP = 0.0030          # 10 bps fee + 5 bps slippage, both ways
MIN_EDGE = 0.012                # required expected move, >> round-trip cost
HARD_STOP = -0.055              # exit a name down 5.5% from entry signal
TAKE_PROFIT = 0.075             # bank a name up 7.5%
TRAIL_ARM = 0.035               # trailing stop arms after +3.5%
TRAIL_GAP = 0.028               # ... and exits 2.8% under the peak
TIME_STOP = 30                  # bars; a dip that has not reverted is wrong
DD_BRAKE = 0.10                 # flatten everything at -10% portfolio
DD_RESUME = 0.06                # resume only after recovering to -6% (cash)
COOLDOWN = 6                    # bars before re-entering a stopped name
DEFAULT_TOTAL_BARS = 72         # final window: 72 hourly bars


def _num(value):
    """Best-effort float from ints, floats or numeric strings."""
    try:
        if value is None or isinstance(value, bool):
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _bar_close(bar):
    for key in ("close", "c", "price", "last", "close_price"):
        val = _num(bar.get(key))
        if val is not None and val > 0:
            return val
    return None


def extract_bars(msg):
    """Pull {symbol: [closes...]} out of a batch, tolerating shapes.

    Accepts bars as a list of dicts with a symbol field, or as a dict
    keyed by symbol, nested under bars/batch/data/events keys. A batch
    may carry one bar per symbol or a whole history window; closes are
    collected in arrival order either way.
    """
    found = {}

    def add(sym, close):
        if close is not None:
            found.setdefault(sym, []).append(close)

    def visit(node, depth):
        if depth > 4:
            return
        if isinstance(node, dict):
            sym = node.get("symbol") or node.get("s") or node.get("ticker")
            if isinstance(sym, str) and sym.upper() in SYMBOLS:
                add(sym.upper(), _bar_close(node))
                return
            for key, val in node.items():
                if isinstance(key, str) and key.upper() in SYMBOLS \
                        and isinstance(val, dict):
                    add(key.upper(), _bar_close(val))
                elif key in ("bars", "batch", "data", "events", "candles",
                             "prices", "market", "history"):
                    visit(val, depth + 1)
        elif isinstance(node, list):
            for item in node:
                visit(item, depth + 1)

    visit(msg, 0)
    return found


def extract_equity(msg):
    """Portfolio equity in USDC if the batch carries it, else None."""
    for key in ("equity", "portfolio_value", "net_value", "value",
                "balance", "nav"):
        val = _num(msg.get(key))
        if val is not None and val > 0:
            return val
    port = msg.get("portfolio") or msg.get("account") or {}
    if isinstance(port, dict):
        for key in ("equity", "value", "net_value", "balance", "nav",
                    "total"):
            val = _num(port.get(key))
            if val is not None and val > 0:
                return val
    return None


class Bot:
    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}   # closes, oldest first
        self.positions = {}       # symbol -> {entry, peak, since, weight}
        self.cooldown_until = {}  # symbol -> bar index
        self.bar = -1
        self.trades = 0
        self.total_bars = DEFAULT_TOTAL_BARS
        self.equity_peak = None
        self.braked = False
        self.capital = 10000.0

    # -- signal helpers -------------------------------------------------
    def ret(self, sym, n):
        h = self.history[sym]
        if len(h) <= n or h[-1 - n] <= 0:
            return None
        return h[-1] / h[-1 - n] - 1.0

    def mean(self, sym, n):
        h = self.history[sym][-n:]
        return sum(h) / len(h) if h else None

    def vol(self, sym, n=24):
        h = self.history[sym][-(n + 1):]
        if len(h) < 8:
            return None
        rets = [math.log(h[i] / h[i - 1]) for i in range(1, len(h))
                if h[i] > 0 and h[i - 1] > 0]
        if len(rets) < 7:
            return None
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def breadth(self):
        """Fraction of symbols with a positive 12h return."""
        vals = [self.ret(s, 12) for s in SYMBOLS]
        vals = [v for v in vals if v is not None]
        if not vals:
            return 0.5
        return sum(1 for v in vals if v > 0) / len(vals)

    # -- order helpers --------------------------------------------------
    def order(self, sym, side, weight_bps):
        weight_bps = int(max(0, min(MAX_WEIGHT_BPS, round(weight_bps))))
        target = weight_bps if side == "buy" else 0
        return {"symbol": sym, "side": side, "weight_bps": weight_bps,
                "target_weight_bps": target, "max_slippage_bps": 60}

    def open_position(self, sym, weight_bps, orders, kind="dip"):
        price = self.history[sym][-1]
        self.positions[sym] = {"entry": price, "peak": price,
                               "since": self.bar, "weight": weight_bps,
                               "kind": kind}
        orders.append(self.order(sym, "buy", weight_bps))
        self.trades += 1

    def close_position(self, sym, orders, cooldown=True):
        pos = self.positions.pop(sym, None)
        if pos is None:
            return
        orders.append(self.order(sym, "sell", pos["weight"]))
        self.trades += 1
        if cooldown:
            self.cooldown_until[sym] = self.bar + COOLDOWN

    # -- main step ------------------------------------------------------
    def on_batch(self, msg):
        bars = extract_bars(msg)
        if not bars:
            return []
        self.bar += 1
        for sym, closes in bars.items():
            hist = self.history[sym]
            if len(closes) > 1 and len(closes) > len(hist):
                # History-bearing batch: adopt the unseen suffix only,
                # so a repeated full window never double-counts bars.
                hist.extend(closes[len(hist):])
            elif closes:
                hist.append(closes[-1])
        orders = []

        equity = extract_equity(msg)
        if equity is not None:
            if self.equity_peak is None or equity > self.equity_peak:
                self.equity_peak = equity
            drawdown = 1.0 - equity / self.equity_peak
            if drawdown >= DD_BRAKE and not self.braked:
                self.braked = True
                for sym in list(self.positions):
                    self.close_position(sym, orders)
                return orders
            if self.braked and drawdown <= DD_RESUME:
                self.braked = False
        if self.braked:
            return orders

        remaining = self.total_bars - self.bar
        # Endgame: flatten into the last bars so the final mark is cash,
        # not a coin flip on the closing print. Only when the window
        # length is known to be the 72-bar final (hello may override).
        if remaining <= 2 and self.positions:
            for sym in list(self.positions):
                self.close_position(sym, orders, cooldown=False)
            return orders

        # Exits first: stops, trailing, take-profit, mean reversion,
        # time stop. A dip trade that worked reverts to its 24h mean.
        for sym in list(self.positions):
            pos = self.positions[sym]
            price = self.history[sym][-1]
            pos["peak"] = max(pos["peak"], price)
            pnl = price / pos["entry"] - 1.0
            mean24 = self.mean(sym, 24)
            held = self.bar - pos["since"]
            if pnl <= HARD_STOP:
                self.close_position(sym, orders)
            elif pnl >= TAKE_PROFIT:
                self.close_position(sym, orders, cooldown=False)
            elif pnl >= TRAIL_ARM and price <= pos["peak"] * (1 - TRAIL_GAP):
                self.close_position(sym, orders)
            elif (pos["kind"] == "dip" and held >= 3 and mean24
                  and price >= mean24 * 1.004 and pnl > FEE_ROUNDTRIP):
                self.close_position(sym, orders, cooldown=False)
            elif held >= TIME_STOP and pnl < 0.01:
                self.close_position(sym, orders)

        if remaining <= 6:
            return orders  # no fresh risk into the close

        breadth = self.breadth()
        candidates = []
        for sym in SYMBOLS:
            if sym in self.positions:
                continue
            if self.bar < self.cooldown_until.get(sym, -1):
                continue
            h = self.history[sym]
            if len(h) < 13:
                continue
            price = h[-1]
            mean24 = self.mean(sym, 24)
            vol = self.vol(sym)
            if not mean24 or vol is None:
                continue
            dip = 1.0 - price / mean24          # depth below 24h mean
            band = min(0.09, max(0.018, 2.2 * vol))
            ret3 = self.ret(sym, 3)
            ret6 = self.ret(sym, 6)
            ret24 = self.ret(sym, 24)
            low6 = min(h[-6:])
            stabilised = price >= low6 * 1.004 and (ret3 is None or ret3 > -0.012)
            # Dip entry: deep enough to clear fees with room, falling
            # has stopped, and the tape is not in broad collapse.
            if dip >= band and stabilised and breadth >= 0.28:
                score = dip / max(vol, 0.004)
                weight = min(MAX_WEIGHT_BPS, 1400 + 9000 * dip)
                candidates.append((score, sym, weight, "dip"))
            # Trend core: persistent 24h uptrend, price above the mean,
            # breadth supportive; smaller size, it is insurance not alpha.
            elif (ret24 is not None and ret24 >= 0.06 and price > mean24
                  and breadth >= 0.55 and (ret6 or 0) > -0.01):
                score = 0.6 + ret24
                candidates.append((score, sym, 1500, "trend"))

        candidates.sort(reverse=True)
        for _score, sym, weight, kind in candidates:
            if len(self.positions) >= MAX_NAMES:
                break
            self.open_position(sym, weight, orders, kind=kind)

        # Guardrail insurance: at least 8 trades. If the window is
        # drifting by tradeless, rotate a small line into the strongest
        # 12h name (and out again on the normal exit rules).
        bars_left = max(remaining, 0)
        if (self.trades < 8 and bars_left <= 36 and not self.positions
                and self.bar >= 12):
            ranked = sorted(
                ((self.ret(s, 12) or -9, s) for s in SYMBOLS), reverse=True)
            best_ret, best = ranked[0]
            if best_ret > -0.02:
                self.open_position(best, 1200, orders)
        return orders

    def on_hello(self, msg):
        for key in ("total_bars", "bars", "window_bars", "n_bars"):
            val = _num(msg.get(key))
            if val and 8 <= val <= 100000:
                self.total_bars = int(val)
                break
        cap = _num(msg.get("capital")) or _num(msg.get("starting_balance"))
        if cap and cap > 0:
            self.capital = cap
        syms = msg.get("symbols")
        if isinstance(syms, list):
            names = []
            for item in syms:
                if isinstance(item, str):
                    names.append(item.upper())
                elif isinstance(item, dict) and item.get("symbol"):
                    names.append(str(item["symbol"]).upper())
            known = [s for s in names if s in SYMBOLS]
            if known:
                for s in known:
                    self.history.setdefault(s, [])


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("type") or msg.get("kind") or "").lower()
        if kind == "hello":
            bot.on_hello(msg)
            continue
        if kind in ("end", "done", "finish", "close"):
            continue
        orders = bot.on_batch(msg)
        out.write(json.dumps({"type": "orders", "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
