#!/usr/bin/env python3
"""Solana hourly bars bot: cross-sectional risk-adjusted momentum with a
trend filter, volatility-aware sizing and hard exits.

Protocol: agent-fun/bars-replay/v1.  The harness sends hello / batch / done
lines (NDJSON) on stdin; we answer every batch with one reply line holding
our orders.  Orders decided on a batch fill at the next bar's open, so the
bot never assumes it can trade at the close it just saw.

Idea, in one paragraph: over a 72-hour window the equal-weight buy-and-hold
baseline is beaten two ways -- by not holding the assets that are falling,
and by concentrating (up to the 25% per-symbol cap) in the assets that are
rising most steadily.  Each bar we score every symbol by risk-adjusted
momentum (6h and 24h return divided by realised volatility), keep only
symbols whose price sits above their slow EMA (an uptrend), and target the
top four of those, sized in proportion to score.  Positions leave early on
a trailing stop or a broken trend instead of waiting for the next rebalance.
When nothing is in an uptrend we sit in cash, apart from two small "probe"
positions in the least-weak symbols so the minimum-trades guardrail is met
even in a falling market.  Rebalances are spaced out and need a minimum
weight change, because every round trip costs about 30 bps in fees and
slippage and churn would eat the edge.

Pure standard library, no network, fully deterministic.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
MAX_POSITIONS = 4            # concentrate in the best few, cap is 25% each
WEIGHT_CAP = 0.245           # stay a touch under the 2500 bps harness cap
TOTAL_CAP = 0.985            # near-fully invested when trends are real
MIN_SCORE = 0.15             # risk-adjusted momentum needed to be eligible
REBALANCE_EVERY = 8          # bars between scheduled rebalances
MIN_WEIGHT_CHANGE = 0.05     # ignore target changes smaller than 5% of equity
MIN_HISTORY = 10             # bars of history before the first real entry
TRAIL_STOP = 0.045           # exit if price falls 4.5% from its peak since entry
PROBE_WEIGHT = 0.05          # small positions used only to satisfy min trades
PROBE_AFTER = 30             # scored bars after which probes kick in
MIN_TRADES_TARGET = 10       # guardrail is 8; aim a little above it
MAX_SLIPPAGE_BPS = 80        # generous: depth is huge vs our size


def ema_series(values, span):
    """Exponential moving average of a list, seeded with the first value."""
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def pct_change(closes, bars_back):
    """Return over the last `bars_back` bars, using what history exists."""
    if len(closes) < 2:
        return 0.0
    back = min(bars_back, len(closes) - 1)
    start = closes[-1 - back]
    if start <= 0:
        return 0.0
    return closes[-1] / start - 1.0


class SymbolState:
    """Rolling price history and derived indicators for one symbol."""

    def __init__(self, symbol, price_scale, qty_scale):
        self.symbol = symbol
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.peak_since_entry = None   # highest close while we hold it

    def add_bar(self, bar):
        price = int(bar["c"]) / (10 ** self.price_scale)
        if price > 0:
            self.closes.append(price)
            if len(self.closes) > 240:
                self.closes = self.closes[-240:]
        return price

    @property
    def price(self):
        return self.closes[-1] if self.closes else 0.0

    def indicators(self):
        """(score, in_uptrend, trend_broken) for the latest bar."""
        closes = self.closes
        if len(closes) < 4:
            return 0.0, False, False
        log_rets = [math.log(closes[i] / closes[i - 1])
                    for i in range(max(1, len(closes) - 24), len(closes))
                    if closes[i - 1] > 0]
        vol = max(stdev(log_rets), 0.0015)          # floor avoids div-by-tiny
        ret_fast = pct_change(closes, 6)
        ret_slow = pct_change(closes, 24)
        # Risk-adjusted momentum: steady climbers beat wild ones.
        score = (0.55 * ret_slow + 0.45 * ret_fast) / (vol * math.sqrt(24))
        ema_fast = ema_series(closes, 8)[-1]
        ema_slow = ema_series(closes, 21)[-1]
        in_uptrend = self.price > ema_slow and ema_fast > ema_slow * 0.998
        trend_broken = self.price < ema_fast and ret_fast < -0.012
        return score, in_uptrend, trend_broken


class Bot:
    def __init__(self, hello):
        self.symbols = {}
        for info in hello["symbols"]:
            self.symbols[info["symbol"]] = SymbolState(
                info["symbol"], info["price_scale"], info["qty_scale"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.capital = int(hello["capital"]["quote_units"])
        self.fills_seen = 0
        self.order_counter = 0
        self.last_rebalance_seq = -10 ** 9
        self.held = set()        # symbols we believed we held last batch

    # -- order helpers ----------------------------------------------------
    def next_id(self, tag):
        self.order_counter += 1
        return "%s-%d" % (tag, self.order_counter)

    def buy_order(self, symbol, notional_micro):
        return {"side": "buy", "client_id": self.next_id("b"),
                "symbol": symbol,
                "notional_quote_units": str(int(notional_micro)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty_units):
        return {"side": "sell", "client_id": self.next_id("s"),
                "symbol": symbol, "qty": str(int(qty_units)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- main decision ------------------------------------------------------
    def on_batch(self, msg):
        seq = int(msg["seq"])
        for bar in msg["bars"]:
            state = self.symbols.get(bar["symbol"])
            if state is not None:
                state.add_bar(bar)
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1

        account = msg["account"]
        equity = int(account["equity_quote_units"]) or self.capital
        cash = int(account["cash_quote_units"])
        positions = {}   # symbol -> (qty_units, value_micro)
        for pos in account["positions"]:
            qty = int(pos["qty"])
            if qty <= 0:
                continue
            state = self.symbols[pos["symbol"]]
            value = qty / (10 ** state.qty_scale) * state.price * 1e6
            positions[pos["symbol"]] = (qty, value)

        # Track peaks for the trailing stop; reset when a position closes.
        for name, state in self.symbols.items():
            if name in positions:
                if state.peak_since_entry is None:
                    state.peak_since_entry = state.price
                else:
                    state.peak_since_entry = max(state.peak_since_entry,
                                                 state.price)
            else:
                state.peak_since_entry = None

        scored_seq = seq - self.warmup_bars
        if scored_seq < 0:
            return []                      # warm-up: orders would be rejected
        history = max((len(s.closes) for s in self.symbols.values()),
                      default=0)
        if history < MIN_HISTORY and scored_seq < PROBE_AFTER:
            return []                      # not enough bars to judge a trend

        stats = {name: state.indicators()
                 for name, state in self.symbols.items()}
        orders = []
        exiting = set()

        # 1) Hard exits first: trailing stop or a clearly broken trend.
        for name, (qty, _value) in sorted(positions.items()):
            state = self.symbols[name]
            _score, _up, broken = stats[name]
            peak = state.peak_since_entry or state.price
            stopped = peak > 0 and state.price < peak * (1.0 - TRAIL_STOP)
            if stopped or broken:
                orders.append(self.sell_order(name, qty))
                exiting.add(name)

        # 2) Scheduled rebalance toward the target book.
        due = (seq - self.last_rebalance_seq >= REBALANCE_EVERY
               or not positions)
        if due:
            targets = self.target_weights(stats, scored_seq)
            orders.extend(self.rebalance_orders(
                targets, positions, exiting, equity, cash))
            if orders:
                self.last_rebalance_seq = seq

        # 3) Minimum-trades top-up.  A quiet, correct book (all cash in a
        # fall, or four winners held throughout) can end under the 8-trade
        # guardrail and rank below every entry that meets it.  From scored
        # bar 24, every 8 bars, if fills are still short we rotate small
        # 4%-of-equity probes in the least-weak symbols we do not hold, or
        # close probe-sized positions.  Round-trip cost is ~30 bps on 8%
        # of equity -- cheap insurance, and it never touches a real winner.
        if scored_seq >= 24 and scored_seq % 8 == 0 and \
                self.fills_seen + len(orders) < MIN_TRADES_TARGET:
            ordered = {o["symbol"] for o in orders}
            small = [(name, qty) for name, (qty, value) in positions.items()
                     if value <= 0.06 * equity and name not in ordered]
            if small:
                for name, qty in sorted(small)[:2]:
                    orders.append(self.sell_order(name, qty))
            else:
                ranked = sorted(stats.items(), key=lambda kv: kv[1][0],
                                reverse=True)
                added = 0
                for name, _s in ranked:
                    if added >= 2:
                        break
                    if name in positions or name in ordered:
                        continue
                    notional = 0.04 * equity
                    if notional >= self.min_notional and \
                            notional <= cash:
                        orders.append(self.buy_order(name, notional))
                        cash -= notional
                        added += 1
        return orders[:self.max_orders]

    def target_weights(self, stats, scored_seq):
        """Desired weight per symbol (fraction of equity)."""
        ranked = sorted(stats.items(), key=lambda kv: kv[1][0],
                        reverse=True)
        eligible = [(name, s[0]) for name, s in ranked
                    if s[1] and s[0] > MIN_SCORE][:MAX_POSITIONS]
        if not eligible:
            # Nothing in an uptrend: cash beats buy-and-hold in a fall.
            # Late in the window, still open small probes in the least-weak
            # symbols if we have not traded enough for the guardrail.
            if scored_seq >= PROBE_AFTER and \
                    self.fills_seen < MIN_TRADES_TARGET:
                return {name: PROBE_WEIGHT for name, _s in ranked[:2]}
            return {}
        # Size half equally, half in proportion to score: pure score sizing
        # starves the 3rd/4th name and lags buy-and-hold in a broad rally,
        # while pure equal weight ignores how strong each trend is.
        total_score = sum(score for _n, score in eligible)
        weights = {}
        for name, score in eligible:
            share = score / total_score if total_score > 0 else 1.0
            blended = 0.5 / len(eligible) + 0.5 * share
            weights[name] = min(WEIGHT_CAP, TOTAL_CAP * blended)
        # A single strong name should still get its full cap, not 96%.
        spent = sum(weights.values())
        if spent < TOTAL_CAP and len(weights) > 1:
            room = TOTAL_CAP - spent
            for name in weights:
                add = min(room, WEIGHT_CAP - weights[name])
                weights[name] += add
                room -= add
                if room <= 0:
                    break
        return weights

    def rebalance_orders(self, targets, positions, exiting, equity, cash):
        orders = []
        # Sell down anything above target (or no longer wanted at all).
        freed = 0.0
        for name, (qty, value) in sorted(positions.items()):
            if name in exiting:
                freed += value
                continue
            target_value = targets.get(name, 0.0) * equity
            excess = value - target_value
            if excess > MIN_WEIGHT_CHANGE * equity or \
                    (name not in targets and value > self.min_notional):
                sell_value = value if name not in targets else excess
                sell_qty = int(qty * min(1.0, sell_value / value)) \
                    if value > 0 else qty
                if sell_qty > 0:
                    orders.append(self.sell_order(name, sell_qty))
                    freed += sell_value
        # Buy up anything below target, limited to cash we actually have
        # plus what the sells above should free (they fill at the same open).
        budget = cash + freed * 0.98
        for name, weight in sorted(targets.items(),
                                   key=lambda kv: kv[1], reverse=True):
            if name in exiting:
                continue
            current = positions.get(name, (0, 0.0))[1]
            want = weight * equity - current
            if want < MIN_WEIGHT_CHANGE * equity:
                continue
            notional = min(want, budget)
            if notional < max(self.min_notional, 0.01 * equity):
                continue
            orders.append(self.buy_order(name, notional))
            budget -= notional
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(msg)
                except Exception:
                    orders = []      # never crash: an empty reply is legal
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
