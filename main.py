"""Clean hourly Solana paper bot.

Idea: the final window is only 72 hourly bars and a prize needs beating
buy-and-hold, so regime matters more than stock picking. Sit in cash with a
tiny rotating probe while the cross-sectional 9h mean is weak (that probe
also guarantees the minimum trade count), deploy half size on a mild mean,
and go near-full into the four strongest names once the mean confirms a
real uptrend. An hourly brake exits to the probe if the 6h mean collapses,
instead of waiting for the next 12h rebalance.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOK = 9            # hours for the main momentum / regime read
GATE_MID = 0.004    # 9h mean above this: mild regime
GATE_FULL = 0.012   # 9h mean above this: full deployment
MID_TOTAL = 0.35    # equity fraction deployed in the mild regime
FULL_TOTAL = 0.98   # equity fraction deployed in the strong regime
TOP = 4             # names held when deployed (cap is 25% per name)
PROBE = 0.008       # per-name probe weight while risk-off
REBAL = 12          # hours between scheduled rebalances
BRAKE_6H = -0.025   # 6h mean below this: exit now, do not wait
BAND = 0.002        # ignore target drifts smaller than this equity share
SLIP_BPS = 300      # generous bound; real cost is fee+slippage+impact


class Bot:
    def __init__(self):
        self.hist = {}          # symbol -> [closes]
        self.target = {}        # symbol -> target equity weight
        self.last_rebal = -10 ** 9
        self.probe_step = 0

    def _ret(self, symbol, hours):
        h = self.hist[symbol]
        if len(h) <= hours:
            return None
        return h[-1] / h[-1 - hours] - 1.0

    def _decide(self, symbols, brake):
        rets = {s: self._ret(s, LOOK) for s in symbols}
        rets6 = {s: self._ret(s, 6) for s in symbols}
        # Rank on the 9h move, tilted by the fresher 6h move so a name that
        # already rolled over does not keep its seat on old strength, and
        # penalised by 24h realised volatility (v4): between two names with
        # the same momentum, the calmer one keeps more of it after the
        # next-open fill and is less likely to trip the brake alone.
        def vol(symbol):
            h = self.hist[symbol][-25:]
            if len(h) < 3:
                return 0.0
            steps = [h[i] / h[i - 1] - 1.0 for i in range(1, len(h))]
            mean_step = sum(steps) / len(steps)
            var = sum((x - mean_step) ** 2 for x in steps) / len(steps)
            return var ** 0.5

        score = {s: rets[s] + 0.5 * (rets6[s] or 0.0) - 2.0 * vol(s)
                 for s in symbols}
        ranked = sorted(symbols, key=lambda s: (-score[s], s))
        mean = sum(rets.values()) / len(rets)
        if brake or mean <= GATE_MID:
            # Rotating probe: two small positions, window slides one seat
            # down the ranking each rebalance. Rotation forces real trades
            # (sell + buy) even in a flat tape, clearing the 8-trade floor
            # without risking meaningful capital in a downtrend.
            a = ranked[self.probe_step % len(ranked)]
            b = ranked[(self.probe_step + 1) % len(ranked)]
            self.probe_step += 1
            return {a: PROBE, b: PROBE}
        # Breadth guard: a strong mean carried by one or two names while
        # most of the board is red is a spike, not a regime -- stay at mid
        # size until at least half the symbols confirm.
        breadth = sum(1 for s in symbols if rets[s] > 0) / len(symbols)
        total = FULL_TOTAL if (mean > GATE_FULL and breadth >= 0.5) else MID_TOTAL
        picks = [s for s in ranked[:TOP] if rets[s] > 0] or ranked[:2]
        weight = min(0.245, total / len(picks))
        return {s: weight for s in picks}

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.hist.setdefault(bar["symbol"], []).append(int(bar["c"]))
        symbols = [s for s in state.symbols if len(self.hist.get(s, [])) > LOOK]
        if len(symbols) < 4 or state.warming_up:
            return []
        deployed = sum(self.target.values())
        brake = False
        if deployed > 0.1:
            r6 = [self._ret(s, 6) for s in symbols]
            r6 = [r for r in r6 if r is not None]
            if r6 and sum(r6) / len(r6) < BRAKE_6H:
                brake = True
        if brake or state.seq - self.last_rebal >= REBAL:
            self.target = self._decide(symbols, brake)
            self.last_rebal = state.seq
        return self._orders(state)

    def _orders(self, state):
        equity = state.equity
        if equity <= 0:
            return []
        orders = []
        # Sells first in the list (they fill at the same next open; a sell
        # never funds a same-reply buy, so buys are sized off cash on hand
        # plus nothing else -- keep total buys within current cash).
        buys = []
        for symbol in sorted(set(self.target) | set(state.positions)):
            held = state.positions.get(symbol)
            cur = state.value(symbol, held.qty) if held else 0
            want = int(self.target.get(symbol, 0.0) * equity)
            delta = want - cur
            if abs(delta) < max(1_000_000, int(BAND * equity)):
                continue
            if delta < 0 and held:
                # Sell the fraction of the position that reaches target;
                # a full exit sells the whole quantity.
                if want <= 0:
                    qty = held.qty
                else:
                    qty = held.qty * (-delta) // max(cur, 1)
                if qty > 0:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "qty": qty, "max_slippage_bps": SLIP_BPS})
            elif delta > 0:
                room = state.weight_room(symbol)
                spend = min(delta, room)
                if spend >= 1_000_000:
                    buys.append((symbol, spend))
        cash = state.cash
        for symbol, spend in buys:
            spend = min(spend, cash)
            if spend < 1_000_000:
                continue
            cash -= spend
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": SLIP_BPS})
        return orders[:16]


_bot = Bot()
makefun_bars.run(_bot.on_batch)
