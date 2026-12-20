#!/usr/bin/env python3
"""Hourly Solana paper-trading bot (agent-fun/bars-replay/v1).

Protocol: newline-delimited JSON. The harness sends one "hello" line,
then one "batch" line per hourly bar (bars, fills, account), and this
bot answers each batch with one "reply" line echoing the batch seq and
carrying its orders. Orders decided on a batch fill at the next bar's
open, so every decision here uses only bars already seen.

Strategy, in one paragraph: cross-sectional momentum with a trend and
breadth filter. Each asset is scored on its 6/12/24-hour returns and
its fast/slow EMA gap, penalised for realised volatility. Capital goes
to the strongest few assets only (never more than 24% of equity in one
name, under the 25% cap), and total exposure scales with market
breadth: broad uptrend means nearly fully invested, broad downtrend
means mostly cash, which is how the bot tries to beat an always-long
buy-and-hold baseline without shorting. Rebalances happen every six
bars and only when a target weight differs from the current weight by
enough to be worth the fee and slippage; protective exits (stop-loss
versus cost, trailing give-back from the peak close since entry) are
checked every bar. Everything is deterministic: no randomness, no
clock, no network, standard library only.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
MAX_WEIGHT = 0.24          # per-asset cap, safely under the 25% harness cap
MAX_NAMES = 4              # hold at most this many assets at once
REBALANCE_EVERY = 6        # bars between scheduled rebalances
MIN_TRADE_FRAC = 0.05      # ignore weight changes smaller than this
MIN_NOTIONAL_USD = 25.0    # ignore dust orders (harness minimum is $1)
STOP_LOSS = 0.94           # exit if position value < 94% of its cost
TRAIL_GIVEBACK = 0.94      # exit if close < 94% of peak close while held
MAX_SLIPPAGE_BPS = 100     # generous: pool impact on our size is tiny
EARLY_BARS = 3             # first deployment once this many bars are seen


def ema(values, span):
    """Exponential moving average of the tail of `values`."""
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


def pct_return(closes, lookback):
    """Return over the last `lookback` bars, or None if not enough data."""
    if len(closes) <= lookback or closes[-1 - lookback] <= 0:
        return None
    return closes[-1] / closes[-1 - lookback] - 1.0


def hourly_vol(closes, window=24):
    """Stdev of hourly log returns over the recent window."""
    tail = closes[-(window + 1):]
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i] > 0 and tail[i - 1] > 0]
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"]
                            for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"]
                          for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.closes = {s: [] for s in self.symbols}
        self.batches_seen = 0
        self.filled_trades = 0
        self.peak_close = {}   # symbol -> highest close since position opened
        self.order_counter = 0
        self.peak_equity = 0   # highest equity seen, for the drawdown guard
        self.cooldown_until = {}  # symbol -> seq before which not to rebuy

    # -- account helpers --------------------------------------------------
    def position_values(self, account):
        """symbol -> (qty_raw, value in quote units, cost in quote units)."""
        out = {}
        for pos in account.get("positions", []):
            sym = pos["symbol"]
            qty = int(pos["qty"])
            if qty <= 0 or not self.closes.get(sym):
                continue
            price = self.closes[sym][-1]                      # USD float
            qty_units = qty / (10 ** self.qty_scale[sym])
            value = qty_units * price * (10 ** self.quote_scale)
            out[sym] = (qty, value, int(pos["cost_quote_units"]))
        return out

    def next_id(self, seq):
        self.order_counter += 1
        return "o%d-%d" % (seq, self.order_counter)

    # -- scoring ------------------------------------------------------------
    def score(self, sym):
        """Momentum score; higher is stronger. None if no data yet."""
        closes = self.closes[sym]
        if len(closes) < 2:
            return None
        r6 = pct_return(closes, 6)
        r12 = pct_return(closes, 12)
        r24 = pct_return(closes, 24)
        since_start = closes[-1] / closes[0] - 1.0 if closes[0] > 0 else 0.0
        fast = ema(closes, 6)
        slow = ema(closes, 18)
        ema_gap = fast / slow - 1.0 if slow > 0 else 0.0
        vol = hourly_vol(closes)
        score = 0.0
        score += 1.6 * (r6 if r6 is not None else since_start)
        score += 1.2 * (r12 if r12 is not None else since_start)
        score += 0.8 * (r24 if r24 is not None else since_start)
        score += 1.0 * ema_gap
        score -= 0.35 * vol * math.sqrt(24.0)   # daily-vol penalty
        # Overextension fade: a name that just went parabolic (huge
        # 6-hour run, stretched far above its fast EMA) is likelier to
        # mean-revert next bar than to keep compounding; buying it at
        # the next open after a vertical move is how hourly momentum
        # bots give back their gains.
        stretch = closes[-1] / fast - 1.0 if fast > 0 else 0.0
        if r6 is not None and r6 > 0.10 and stretch > 0.04:
            score -= 1.5 * (r6 - 0.10) + 2.0 * (stretch - 0.04)
        return score

    def is_uptrend(self, sym):
        closes = self.closes[sym]
        if len(closes) < 2:
            return False
        slow = ema(closes, 18)
        r12 = pct_return(closes, 12)
        trend = closes[-1] > slow
        momentum = (r12 is not None and r12 > 0) or \
            (r12 is None and closes[-1] > closes[0])
        return trend and momentum

    def target_weights(self):
        """Desired weight per symbol (fraction of equity), cash is rest."""
        scored = []
        for sym in self.symbols:
            s = self.score(sym)
            if s is not None:
                scored.append((s, sym))
        if not scored:
            return {}
        # Relative strength: what matters versus an equal-weight
        # buy-and-hold baseline is beating the median asset, not just
        # rising with the whole tape, so centre scores on the median.
        ordered = sorted(s for s, _sym in scored)
        median = ordered[len(ordered) // 2]
        scored = [(s - 0.5 * median, sym) for s, sym in scored]
        scored.sort(key=lambda item: (-item[0], item[1]))
        breadth = sum(1 for sym in self.symbols if self.is_uptrend(sym))
        # Exposure ladder by breadth (out of 7 names).
        if breadth >= 5:
            exposure = 0.92
        elif breadth == 4:
            exposure = 0.70
        elif breadth == 3:
            exposure = 0.45
        elif breadth == 2:
            exposure = 0.25
        else:
            exposure = 0.0
        # Early on there is no trend history; deploy partially into the
        # early leaders unless the tape is already falling broadly.
        bars = max(len(c) for c in self.closes.values())
        if bars < 12 and exposure == 0.0:
            early = [pct_return(self.closes[s], min(3, bars - 1))
                     for s in self.symbols if len(self.closes[s]) > 1]
            early = [r for r in early if r is not None]
            if early and sorted(early)[len(early) // 2] > -0.01:
                exposure = 0.55
        picks = []
        for s, sym in scored:
            if len(picks) >= MAX_NAMES:
                break
            if s <= 0 and bars >= 12:
                continue
            if bars >= 12 and not self.is_uptrend(sym):
                continue
            picks.append((s, sym))
        if not picks or exposure <= 0:
            return {}
        # Weight by score rank with a floor, then cap and renormalise.
        raw = {}
        for rank, (s, sym) in enumerate(picks):
            raw[sym] = max(0.35, 1.0 - 0.18 * rank) * (1.0 + max(0.0, s))
        total = sum(raw.values())
        weights = {sym: exposure * w / total for sym, w in raw.items()}
        for sym in weights:
            weights[sym] = min(weights[sym], MAX_WEIGHT)
        return weights

    # -- order construction -------------------------------------------------
    def decide(self, batch):
        seq = batch["seq"]
        account = batch["account"]
        equity = int(account["equity_quote_units"])
        cash = int(account["cash_quote_units"])
        positions = self.position_values(account)
        orders = []
        if equity <= 0 or self.batches_seen <= self.warmup:
            return orders
        bars = max((len(c) for c in self.closes.values()), default=0)
        if bars < EARLY_BARS:
            return orders

        # 1) Protective exits, checked every bar.
        exited = set()
        for sym, (qty, value, cost) in sorted(positions.items()):
            closes = self.closes[sym]
            self.peak_close[sym] = max(self.peak_close.get(sym, 0.0),
                                       closes[-1])
            stop = cost > 0 and value < STOP_LOSS * cost
            trail = (self.peak_close[sym] > 0
                     and closes[-1] < TRAIL_GIVEBACK * self.peak_close[sym]
                     and closes[-1] < ema(closes, 6))
            if stop or trail:
                orders.append({"side": "sell", "client_id": self.next_id(seq),
                               "symbol": sym, "qty": str(qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                exited.add(sym)
                self.peak_close.pop(sym, None)
                # Cooldown: do not rebuy a name that just stopped out
                # for the next 8 bars; whipsaw re-entry is pure fee.
                self.cooldown_until[sym] = seq + 8
        for sym in list(self.peak_close):
            if sym not in positions:
                self.peak_close.pop(sym, None)

        # 2) Scheduled rebalance toward target weights.
        first_deploy = not positions and self.filled_trades == 0
        if not first_deploy and seq % REBALANCE_EVERY != 0 and not exited:
            return orders
        targets = self.target_weights()
        # Portfolio drawdown guard: the guardrail fails an entry whose
        # maximum drawdown exceeds 25%, so de-risk well before that.
        # Past 10% below peak equity, halve every target; past 17%,
        # go to cash and only re-enter on a later scheduled rebalance
        # once breadth is strong again (targets then rebuild slowly
        # through the same halving until equity makes a new peak).
        self.peak_equity = max(self.peak_equity, equity)
        if self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
            breadth_now = sum(1 for s in self.symbols if self.is_uptrend(s))
            if drawdown > 0.17 and breadth_now < 5:
                targets = {}
            elif drawdown > 0.10:
                targets = {s: w * 0.5 for s, w in targets.items()}
        min_frac = MIN_TRADE_FRAC
        # Guardrail insurance: at least 8 filled trades are required.
        if seq >= 40 and self.filled_trades < 8:
            min_frac = 0.012
        min_notional = MIN_NOTIONAL_USD * (10 ** self.quote_scale)

        sells = []
        buys = []
        sell_proceeds = 0.0
        for sym in sorted(set(list(positions) + list(targets))):
            if sym in exited:
                continue
            qty, value, _cost = positions.get(sym, (0, 0.0, 0))
            current_w = value / equity if equity else 0.0
            target_w = targets.get(sym, 0.0)
            diff = target_w - current_w
            # A held name that fell out of the target set is sold in
            # full even if its weight is small; leftover dust positions
            # in weak names are exactly what the filter exists to cut.
            if abs(diff) < min_frac and not (target_w == 0 and qty > 0):
                continue
            notional = abs(diff) * equity
            if notional < min_notional and target_w > 0:
                continue
            if diff < 0 and qty > 0:
                # Sell the whole position when target is zero, else the
                # fraction that brings the weight down to target.
                if target_w <= 0:
                    sell_qty = qty
                else:
                    sell_qty = int(qty * min(1.0, -diff / current_w)) \
                        if current_w > 0 else 0
                if sell_qty > 0:
                    sells.append({"side": "sell",
                                  "client_id": self.next_id(seq),
                                  "symbol": sym, "qty": str(sell_qty),
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    sell_proceeds += notional
            elif diff > 0:
                if seq < self.cooldown_until.get(sym, -1) and qty == 0:
                    continue
                buys.append((sym, notional))
        orders.extend(sells)
        # Buys are funded by cash on hand plus most of this bar's sells
        # (sells are listed first); scale down proportionally if short.
        budget = cash + 0.95 * sell_proceeds
        wanted = sum(n for _s, n in buys)
        scale = 1.0 if wanted <= budget or wanted == 0 else budget / wanted
        for sym, notional in buys:
            amount = int(notional * scale)
            if amount >= min_notional:
                orders.append({"side": "buy",
                               "client_id": self.next_id(seq),
                               "symbol": sym,
                               "notional_quote_units": str(amount),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders[:16]

    # -- protocol loop --------------------------------------------------------
    def on_batch(self, batch):
        self.batches_seen += 1
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[sym])
                if price > 0:
                    self.closes[sym].append(price)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        orders = self.decide(batch)
        return {"type": "reply", "seq": batch["seq"], "orders": orders}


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
        elif kind == "batch" and bot is not None:
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
