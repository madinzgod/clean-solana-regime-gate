"""Clean Solana Regime Gate, v11 fresh re-author.

Idea in one breath: look at how the whole seven-name Solana basket has
moved over the last nine hourly bars. That average decides how brave to
be. A weak tape earns only a tiny rotating probe so the bot keeps
trading; a moderately positive tape gets a partial deployment into the
strongest names; a strong tape with broad participation goes almost
fully invested across the top four. A separate six-hour average acts
as an emergency brake between scheduled rebalances.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))
import makefun_bars  # noqa: E402

# Smallest order the venue will accept, in quote units.
SMALLEST_ORDER = 1_000_000
# Ignore target drift smaller than this fraction of equity.
DRIFT_TOLERANCE = 0.004
SLIPPAGE_LIMIT_BPS = 300
# Hours between scheduled rebalances once trading has started.
REBALANCE_GAP = 12
# Per-name ceiling: four names at this weight is 98% deployed.
PER_NAME_CAP = 0.245
# Six-hour basket average below this triggers the hourly brake.
BRAKE_LEVEL = -0.020
# Probe size per name while the regime is risk-off.
PROBE_WEIGHT = 0.008
# Partial deployment used in the middle regime. Forty percent rather
# than thirty-five: once the nine-hour basket mean clears +0.4% the
# tape is confirmed, and staying at 35% leaves the entry underweight
# through exactly the stretch the gate was built to catch.
MID_DEPLOYMENT = 0.40

_closes = {}
_rebalance_count = 0
_last_rebalance_seq = None


def _momentum(closes):
    """Return (nine-bar return, six-bar return) ending at the last close."""
    newest = closes[-1]
    nine = newest / closes[-10] - 1.0
    six = newest / closes[-7] - 1.0
    return nine, six


def _desired_weights(ranked, basket_mean9, breadth, rotation):
    """Map symbol -> target weight for the current regime.

    ``ranked`` rows are (symbol, ret9, ret6), strongest first.
    """
    if basket_mean9 <= 0.004:
        # Risk-off: hold only two probe positions, and slide the pair
        # one seat down the ranking at every rebalance so positions
        # actually rotate instead of freezing for the whole window.
        first = rotation % len(ranked)
        second = (first + 1) % len(ranked)
        return {ranked[first][0]: PROBE_WEIGHT, ranked[second][0]: PROBE_WEIGHT}

    if basket_mean9 > 0.012 and breadth >= 0.5:
        # Strong and broad: fill the top four up to the per-name cap.
        return {row[0]: PER_NAME_CAP for row in ranked[:4]}

    # Middle ground, including strength without breadth: spread the
    # partial deployment over whichever top-four names are actually
    # positive over nine hours; fall back to the top two if none are.
    picks = [row[0] for row in ranked[:4] if row[1] > 0]
    if not picks:
        picks = [row[0] for row in ranked[:2]]
    each = min(PER_NAME_CAP, MID_DEPLOYMENT / len(picks))
    return {symbol: each for symbol in picks}


def _build_orders(state, desired):
    """Translate target weights into sell-then-buy orders for this bar."""
    equity = state.equity
    tolerance = DRIFT_TOLERANCE * equity
    # Every name we might touch: desired names first, then held names
    # that should be exited because they fell out of the target set.
    symbols = list(desired)
    symbols.extend(s for s in state.positions if s not in desired)

    sells = []
    buys = []
    spendable = state.cash

    for symbol in symbols:
        holding = state.positions.get(symbol)
        held_value = state.value(symbol, holding.qty) if holding else 0
        wanted_value = desired.get(symbol, 0.0) * equity
        gap = wanted_value - held_value
        if abs(gap) <= tolerance:
            continue

        if gap < 0:
            if wanted_value <= 0:
                sell_qty = holding.qty
            elif held_value > 0:
                # Ceiling division on the proportional quantity: a
                # floored quantity would leave the position slightly
                # overweight after every single rebalance.
                excess = int(-gap)
                sell_qty = -(-holding.qty * excess // held_value)
                sell_qty = min(holding.qty, sell_qty)
            else:
                sell_qty = 0
            if sell_qty > 0 and state.value(symbol, sell_qty) >= SMALLEST_ORDER:
                sells.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": sell_qty,
                        "max_slippage_bps": SLIPPAGE_LIMIT_BPS,
                    }
                )
        else:
            # Buys are funded only by cash already on hand; proceeds
            # from sells in this same reply arrive too late to spend.
            # The per-name weight room caps the order as well.
            amount = int(min(gap, state.weight_room(symbol), spendable))
            if amount >= SMALLEST_ORDER:
                spendable -= amount
                buys.append(
                    {
                        "side": "buy",
                        "symbol": symbol,
                        "notional_quote_units": amount,
                        "max_slippage_bps": SLIPPAGE_LIMIT_BPS,
                    }
                )

    return (sells + buys)[:16]


def on_batch(state, batch):
    global _rebalance_count, _last_rebalance_seq

    for bar in batch["bars"]:
        series = _closes.setdefault(bar["symbol"], [])
        series.append(int(bar["c"]))
        del series[:-30]

    if state.warming_up or state.equity <= 0:
        return []

    # A symbol joins the ranking only once ten closes exist, which is
    # what a nine-bar return needs, with positive anchor prices.
    stats = {}
    for symbol, series in _closes.items():
        if len(series) > 9 and series[-10] > 0 and series[-7] > 0:
            stats[symbol] = _momentum(series)
    if len(stats) < 4:
        return []

    # Rank mainly on nine-hour strength, tilted by the fresher
    # six-hour move; symbol name breaks ties deterministically.
    ranked = sorted(
        ((symbol, ret9, ret6) for symbol, (ret9, ret6) in stats.items()),
        key=lambda row: (-(row[1] + 0.5 * row[2]), row[0]),
    )
    basket_mean9 = sum(row[1] for row in ranked) / len(ranked)
    basket_mean6 = sum(row[2] for row in ranked) / len(ranked)
    breadth = sum(1 for row in ranked if row[1] > 0) / len(ranked)

    deployed_value = sum(
        state.value(symbol, holding.qty)
        for symbol, holding in state.positions.items()
    )
    deployed_fraction = deployed_value / state.equity if state.equity > 0 else 0.0

    # The brake only matters when real money is deployed; a probe-only
    # book is already as defensive as this strategy gets.
    brake_tripped = deployed_fraction > 0.10 and basket_mean6 < BRAKE_LEVEL

    # Trade as soon as the nine-bar history exists, then every twelve
    # bars from that first decision. Anchoring to a fixed sequence
    # phase instead would sit in cash through the opening move.
    due = (
        _last_rebalance_seq is None
        or state.seq - _last_rebalance_seq >= REBALANCE_GAP
    )
    if not due and not brake_tripped:
        return []

    if brake_tripped:
        # Fast reversal: collapse straight back to the probe pair by
        # feeding the weight builder a risk-off basket mean.
        desired = _desired_weights(ranked, 0.0, breadth, _rebalance_count)
    else:
        desired = _desired_weights(ranked, basket_mean9, breadth, _rebalance_count)

    if due:
        _rebalance_count += 1
        _last_rebalance_seq = state.seq
    return _build_orders(state, desired)


makefun_bars.run(on_batch)
