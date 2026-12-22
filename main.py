"""Clean Solana Regime Gate (v10 re-author).

Cross-sectional 9-hour momentum decides how much capital is deployed;
6-hour momentum only tilts the ranking and acts as an hourly brake.
Risk-off still rotates small probe positions so the entry keeps trading
instead of sitting in cash for the whole window. v10 tightens the
hourly brake to -2.0% mean 6h return (from -2.5%) so a fast reversal
exits to the probe pair one bar sooner, and lifts mid-regime deployment
to 40% (from 35%) so a confirmed-but-not-euphoric tape is not underweight.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MIN_NOTIONAL = 1_000_000
DRIFT_BAND = 0.004
MAX_SLIPPAGE_BPS = 300
REBALANCE_EVERY = 12
NAME_CAP = 0.245
BRAKE_MEAN6 = -0.020

_history = {}
_rebalances = 0
_last_rebalance = None


def _returns(closes):
    """(9-bar return, 6-bar return) from the newest close."""
    last = closes[-1]
    return last / closes[-10] - 1.0, last / closes[-7] - 1.0


def _targets(ranked, mean9, breadth, rotation):
    """Target weights by symbol for one decision."""
    if mean9 <= 0.004:
        # Risk-off probe: two names at 0.8% each, the pair sliding one
        # ranking seat per rebalance so trades keep happening.
        start = rotation % len(ranked)
        pair = [ranked[start][0], ranked[(start + 1) % len(ranked)][0]]
        return {symbol: 0.008 for symbol in pair}

    if mean9 > 0.012 and breadth >= 0.5:
        return {symbol: NAME_CAP for symbol, _, _ in ranked[:4]}

    # Mid regime (also the fallback when strength lacks breadth):
    # 40% spread equally over positive top-4 names, capped per name.
    chosen = [symbol for symbol, ret9, _ in ranked[:4] if ret9 > 0]
    if not chosen:
        chosen = [symbol for symbol, _, _ in ranked[:2]]
    weight = min(NAME_CAP, 0.40 / len(chosen))
    return {symbol: weight for symbol in chosen}


def _orders(state, targets):
    equity = state.equity
    band = DRIFT_BAND * equity
    symbols = list(targets) + [s for s in state.positions if s not in targets]
    sells = []
    buys = []
    cash_left = state.cash

    for symbol in symbols:
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        target = targets.get(symbol, 0.0) * equity
        diff = target - current
        if abs(diff) <= band:
            continue
        if diff < 0:
            if target <= 0:
                qty = held.qty
            elif current > 0:
                # Round up: flooring the proportional qty would leave the
                # position sitting above its target weight every rebalance.
                qty = min(held.qty, -(-held.qty * int(-diff) // current))
            else:
                qty = 0
            if qty > 0 and state.value(symbol, qty) >= MIN_NOTIONAL:
                sells.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
        else:
            # Sells in this same reply do not fund buys: only the cash
            # already on hand and the per-name weight room bound a buy.
            amount = int(min(diff, state.weight_room(symbol), cash_left))
            if amount >= MIN_NOTIONAL:
                cash_left -= amount
                buys.append(
                    {
                        "side": "buy",
                        "symbol": symbol,
                        "notional_quote_units": amount,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
    return (sells + buys)[:16]


def on_batch(state, batch):
    global _rebalances, _last_rebalance
    for bar in batch["bars"]:
        closes = _history.setdefault(bar["symbol"], [])
        closes.append(int(bar["c"]))
        del closes[:-30]

    if state.warming_up or state.equity <= 0:
        return []

    stats = {}
    for symbol, closes in _history.items():
        if len(closes) > 9 and closes[-10] > 0 and closes[-7] > 0:
            stats[symbol] = _returns(closes)
    if len(stats) < 4:
        return []

    ranked = sorted(
        ((symbol, ret9, ret6) for symbol, (ret9, ret6) in stats.items()),
        key=lambda row: (-(row[1] + 0.5 * row[2]), row[0]),
    )
    mean9 = sum(row[1] for row in ranked) / len(ranked)
    mean6 = sum(row[2] for row in ranked) / len(ranked)
    breadth = sum(1 for row in ranked if row[1] > 0) / len(ranked)

    deployed = (
        sum(state.value(symbol, held.qty) for symbol, held in state.positions.items())
        / state.equity
        if state.equity > 0
        else 0.0
    )
    brake = deployed > 0.10 and mean6 < BRAKE_MEAN6
    # First decision as soon as the 9-bar history exists, then every 12
    # bars from there; waiting for a fixed seq phase would sit in cash
    # through the opening move the gate is meant to catch.
    scheduled = (
        _last_rebalance is None or state.seq - _last_rebalance >= REBALANCE_EVERY
    )
    if not scheduled and not brake:
        return []

    if brake:
        # Hourly brake: drop straight to the risk-off probe pair.
        targets = _targets(ranked, 0.0, breadth, _rebalances)
    else:
        targets = _targets(ranked, mean9, breadth, _rebalances)
    if scheduled:
        _rebalances += 1
        _last_rebalance = state.seq
    return _orders(state, targets)


makefun_bars.run(on_batch)
