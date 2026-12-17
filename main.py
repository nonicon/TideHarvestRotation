"""TideHarvest Rotation: a core-and-reserve hourly Solana strategy.

The bot speaks the agent-fun/bars-replay/v1 line protocol directly: one JSON
hello, then one batch per bar, and exactly one reply per batch echoing its
sequence number. Orders decided on a bar fill at the next bar's open, so the
strategy is built around three facts of the replay: round-trip costs (fee,
modelled slippage and constant-product price impact) punish frequent
rotation, the position cap lets a handful of names carry the book, and a
72-hour window is too short to wait for slow indicators before taking any
exposure at all.

Design, in order of importance:

1. Core first. On the first tradable bar, with no usable history, the bot
   buys an equal-weight core across the whole universe with about three
   fifths of the capital. That keeps it close to the buy-and-hold baseline
   from the first fill instead of donating the first day to cash, while the
   reserve stays available for a better-informed deployment. If a warm-up
   supplied at least eighteen bars of history, the core step is skipped and
   the first allocation already follows the ranking below.
2. Rank, then tilt. Every twelve hours first, then daily, each symbol is
   scored by volatility-normalised returns over several horizons: a small
   contrarian term on the last six hours (hourly crypto moves overextend),
   and momentum terms on the twelve, twenty-four and forty-eight hour
   horizons. Target weights start from equal weight and tilt by rank, so
   the book leans into relative strength without abandoning diversification
   or paying to fully exit names that may only be pausing.
3. Regime-scaled exposure. When the median score says the whole universe is
   falling together, total exposure is scaled down in two steps; otherwise
   the book stays fully invested, because beating buy-and-hold in a rising
   window requires being invested. The scale never reaches zero: a hard
   cash switch whipsaws badly in a mean-reverting tape.
4. Low turnover. Rebalances happen on a fixed sparse schedule, a no-trade
   band ignores small weight drift, and the buy leg of a rebalance is sent
   on the following bar, once the sell proceeds have landed in cash (a
   reply's sells never fund its own buys). Between rebalances the bot sends
   nothing, which keeps fees and price impact near the minimum needed to
   express the view.

Everything is deterministic: no clock, no environment, no randomness, and
ties in the ranking break by symbol name. Only the standard library is used.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# Share of capital placed in the equal-weight core on the opening bar.
CORE_FRACTION = 0.62
# History (bars per symbol) that makes the first allocation rank-based.
WARM_HISTORY = 18
# First rebalance bar (relative to the first tradable bar), then daily.
FIRST_REBALANCE = 12
REBALANCE_EVERY = 24
# Weight drift below this fraction of equity is not worth trading on.
NO_TRADE_BAND = 0.035
# Rank tilts added to equal weight, best symbol first (seven names).
RANK_TILTS = (0.075, 0.05, 0.022, 0.0, -0.022, -0.05, -0.075)
# A held name is trimmed toward this floor rather than sold to zero by tilt.
WEIGHT_FLOOR = 0.015
# Score horizons and weights: (hours, weight). The six-hour term is
# contrarian; the longer terms follow the trend.
HORIZONS = ((6, -0.25), (12, 0.35), (24, 0.65), (48, 0.35))
# Volatility is estimated from at most this many hourly log returns.
VOL_WINDOW = 24
VOL_FLOOR = 0.003
# Exposure steps by median score: (score below, exposure).
EXPOSURE_STEPS = ((-0.9, 0.65), (-0.45, 0.82))
# A broad one-day crash also caps exposure, whatever the scores say.
CRASH_RETURN_24H = -0.08
CRASH_EXPOSURE = 0.65
# Orders may fill up to this far past the decision close. Wide enough that
# a volatile open does not reject the trade, tight enough to refuse a gap.
MAX_SLIPPAGE_BPS = 300


class Strategy:
    """State and decisions for one replay run."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [entry["symbol"] for entry in hello["symbols"]]
        self.scales = {entry["symbol"]: entry for entry in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_weight = int(hello["caps"]["max_weight_bps"]) / 10000.0
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest_close = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.target = None
        self.buy_leg_until = -1
        self.order_counter = 0

    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            close = int(bar["c"])
            self.closes[symbol].append(close)
            self.latest_close[symbol] = close
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            entry["symbol"]: int(entry["qty"]) for entry in account["positions"]
        }

    def position_value(self, symbol):
        """Current value of the held quantity, in quote units."""
        qty = self.positions.get(symbol, 0)
        close = self.latest_close.get(symbol)
        if qty <= 0 or close is None:
            return 0
        entry = self.scales[symbol]
        numerator = qty * close * 10 ** self.quote_scale
        denominator = 10 ** (int(entry["qty_scale"]) + int(entry["price_scale"]))
        return numerator // denominator

    def volatility(self, symbol):
        closes = self.closes[symbol]
        returns = []
        start = max(1, len(closes) - VOL_WINDOW)
        for index in range(start, len(closes)):
            if closes[index - 1] > 0 and closes[index] > 0:
                returns.append(math.log(closes[index] / closes[index - 1]))
        if len(returns) < 3:
            return 0.01
        mean = sum(returns) / len(returns)
        variance = sum((value - mean) ** 2 for value in returns) / len(returns)
        return max(math.sqrt(variance), VOL_FLOOR)

    def score(self, symbol):
        """Volatility-normalised multi-horizon score, or None without data."""
        closes = self.closes[symbol]
        if len(closes) < 7:
            return None
        vol = self.volatility(symbol)
        total = 0.0
        weight_sum = 0.0
        for hours, weight in HORIZONS:
            if len(closes) > hours and closes[-1 - hours] > 0:
                move = closes[-1] / closes[-1 - hours] - 1.0
                total += weight * move / (vol * math.sqrt(hours))
                weight_sum += abs(weight)
        if weight_sum == 0.0:
            return None
        return total / weight_sum

    def ranked_target(self):
        """Target weights from the ranking, scaled by the market regime."""
        scores = {}
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None and symbol in self.latest_close:
                scores[symbol] = value
        if len(scores) < 3:
            return None
        ranked = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
        equal = 1.0 / len(self.symbols)
        cap = max(0.05, self.max_weight - 0.005)
        weights = {}
        for rank, symbol in enumerate(ranked):
            tilt = RANK_TILTS[rank] if rank < len(RANK_TILTS) else -0.075
            weights[symbol] = min(cap, max(WEIGHT_FLOOR, equal + tilt))
        ordered_scores = sorted(scores.values())
        median = ordered_scores[len(ordered_scores) // 2]
        if len(ordered_scores) % 2 == 0:
            median = 0.5 * (ordered_scores[len(ordered_scores) // 2 - 1] + median)
        exposure = 1.0
        for threshold, level in EXPOSURE_STEPS:
            if median < threshold:
                exposure = level
        day_moves = []
        for symbol in ranked:
            closes = self.closes[symbol]
            if len(closes) > 24 and closes[-25] > 0:
                day_moves.append(closes[-1] / closes[-25] - 1.0)
        if day_moves:
            day_moves.sort()
            if day_moves[len(day_moves) // 2] < CRASH_RETURN_24H:
                exposure = min(exposure, CRASH_EXPOSURE)
        total = sum(weights.values())
        if total <= 0:
            return None
        return {symbol: weight * exposure / total for symbol, weight in weights.items()}

    def core_target(self):
        priced = [symbol for symbol in self.symbols if symbol in self.latest_close]
        if not priced:
            return None
        slice_weight = min(CORE_FRACTION / len(priced), self.max_weight - 0.005)
        return {symbol: slice_weight for symbol in priced}

    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def orders_toward_target(self, include_sells):
        """Orders moving current weights toward self.target within the band."""
        if self.target is None or self.equity <= 0:
            return []
        sells = []
        buys = []
        cash_left = self.cash
        for symbol in self.symbols:
            current = self.position_value(symbol) / self.equity
            goal = self.target.get(symbol, 0.0)
            drift = current - goal
            if include_sells and drift > NO_TRADE_BAND and symbol in self.positions:
                qty = self.positions[symbol]
                if goal <= 0.001:
                    sell_qty = qty
                else:
                    sell_qty = int(qty * drift / current) if current > 0 else 0
                if sell_qty > 0:
                    sells.append(
                        {
                            "side": "sell",
                            "client_id": self.next_id(),
                            "symbol": symbol,
                            "qty": str(sell_qty),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            elif drift < -NO_TRADE_BAND and symbol in self.latest_close:
                amount = int(-drift * self.equity)
                # Never ask for more than the per-symbol weight cap allows,
                # even if the target itself was built for a wider universe.
                room = int((self.max_weight - 0.005 - current) * self.equity)
                amount = min(amount, cash_left, room)
                if amount >= max(self.min_notional, 1):
                    buys.append(
                        {
                            "side": "buy",
                            "client_id": self.next_id(),
                            "symbol": symbol,
                            "notional_quote_units": str(amount),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
                    cash_left -= amount
        return (sells + buys)[: self.max_orders]

    def decide(self, seq):
        """Orders for this batch; seq counts every batch, warm-up included."""
        if seq < self.warmup_bars:
            return []
        bar = seq - self.warmup_bars
        if bar == 0:
            history = min((len(self.closes[s]) for s in self.symbols), default=0)
            if history >= WARM_HISTORY:
                self.target = self.ranked_target() or self.core_target()
            else:
                self.target = self.core_target()
            self.buy_leg_until = bar + 1
            return self.orders_toward_target(include_sells=False)
        if bar >= FIRST_REBALANCE and (bar - FIRST_REBALANCE) % REBALANCE_EVERY == 0:
            new_target = self.ranked_target()
            if new_target is not None:
                self.target = new_target
            self.buy_leg_until = bar + 1
            return self.orders_toward_target(include_sells=True)
        if bar <= self.buy_leg_until:
            # Sell proceeds from the rebalance bar are in cash now; complete
            # the buy leg, and retry any core buy the market refused.
            return self.orders_toward_target(include_sells=False)
        return []


def main():
    strategy = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            if message.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (message.get("protocol"),))
            strategy = Strategy(message)
        elif kind == "batch":
            if strategy is None:
                raise SystemExit("batch before hello")
            strategy.apply_batch(message)
            orders = strategy.decide(int(message["seq"]))
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unexpected message type: %r" % (kind,))


if __name__ == "__main__":
    main()
