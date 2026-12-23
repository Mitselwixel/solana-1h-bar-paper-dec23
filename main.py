"""Trend-filtered momentum rotation for hourly Solana paper bars.

Idea, in plain terms: only hold assets that are already moving up on
several horizons at once, size them by how clean that move is relative
to their own hourly noise, and let the share of assets in an uptrend
decide how much of the account is invested at all. When nothing is
trending, the bot sits in cash instead of donating fees to a falling
market. Rebalances are spaced out and small drifts are ignored, so
round-trip costs (fee plus modelled slippage) stay a minor drag.

Deterministic, standard library only, no clock, no randomness, no
network. Orders decided on one bar fill at the next bar's open under
the bars-replay/v1 harness; sells in a reply cannot fund buys in the
same reply, so after a rotation out of a position the bot re-checks
on the following bar to deploy the freed cash.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

REBALANCE_EVERY = 3          # bars between scheduled rebalances
DRIFT = 0.03                 # ignore target changes under 3% of equity
MIN_TRADE_USDC = 20          # and under twenty dollars
TOP_N = 4                    # at most four holdings at once
MAX_WEIGHT = 0.25            # harness cap per symbol
SLIPPAGE_BPS = 300           # generous bound; impact on these pools is tiny
MIN_HISTORY = 8              # bars needed before the first decision
assert 0 < MAX_WEIGHT <= 0.25 and TOP_N >= 1  # stay inside harness caps

history = {}                 # symbol -> list of closes (ints, as sent)
ema24 = {}                   # symbol -> float EMA of closes
last_rebalance = -10 ** 9
follow_up = False            # re-check next bar after selling
orders_sent = 0
peak_equity = 0


def note_bars(batch):
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        close = int(bar["c"])
        history.setdefault(symbol, []).append(close)
        k = 2.0 / 25.0
        ema24[symbol] = close if symbol not in ema24 else close * k + ema24[symbol] * (1.0 - k)


def lookback_return(closes, hours):
    hours = min(hours, len(closes) - 1)
    if hours <= 0:
        return 0.0
    return closes[-1] / closes[-1 - hours] - 1.0


def hourly_volatility(closes, hours=24):
    window = closes[-(hours + 1):]
    if len(window) < 4:
        return 0.01
    moves = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
    mean = sum(moves) / len(moves)
    variance = sum((m - mean) ** 2 for m in moves) / len(moves)
    return max(math.sqrt(variance), 0.002)


def target_weights(state):
    """Desired weight per symbol; anything absent should be sold."""
    scores = {}
    for symbol, closes in history.items():
        if len(closes) < MIN_HISTORY:
            continue
        if closes[-1] <= ema24[symbol]:
            continue  # below its own trend line: not a candidate
        momentum = (
            0.5 * lookback_return(closes, 12)
            + 0.3 * lookback_return(closes, 24)
            + 0.2 * lookback_return(closes, 6)
        )
        score = momentum / hourly_volatility(closes)
        if score > 0:
            scores[symbol] = score
    if not scores:
        return {}
    ranked = sorted(scores, key=lambda s: scores[s], reverse=True)[:TOP_N]
    # Breadth scales exposure: a lone riser gets a cautious stake,
    # a market-wide uptrend gets fully invested (subject to the cap).
    breadth = len(scores) / max(len(history), 1)
    exposure = 0.4 + 0.6 * breadth
    # Drawdown brake: protect the guardrail before chasing return.
    if peak_equity and state.equity < 0.88 * peak_equity:
        exposure *= 0.5
    if peak_equity and state.equity < 0.82 * peak_equity:
        return {}
    total = sum(scores[s] for s in ranked)
    return {s: min(MAX_WEIGHT, exposure * scores[s] / total) for s in ranked}


def on_batch(state, batch):
    global last_rebalance, follow_up, orders_sent, peak_equity
    note_bars(batch)
    peak_equity = max(peak_equity, state.equity)
    if state.warming_up:
        return []
    tradable = state.seq - state.warmup_bars
    # Late in a short window with too few trades, check every bar so
    # the minimum-trade guardrail is met by real rebalances.
    hungry = tradable >= 48 and orders_sent < 8
    if not follow_up and not hungry and tradable - last_rebalance < REBALANCE_EVERY:
        return []
    if max((len(c) for c in history.values()), default=0) < MIN_HISTORY:
        return []
    last_rebalance = tradable
    follow_up = False

    targets = target_weights(state)
    equity = state.equity
    threshold = max(MIN_TRADE_USDC * 1_000_000, int(DRIFT * equity))
    orders = []

    # Sells first: trim or exit anything above its target weight.
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        held_value = state.value(symbol, held.qty)
        want_value = int(targets.get(symbol, 0.0) * equity)
        excess = held_value - want_value
        if excess <= threshold or held_value <= 0:
            continue
        if want_value == 0:
            qty = held.qty
        else:
            qty = min(held.qty, held.qty * excess // held_value)
        if qty > 0:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })

    # Buys only from cash already on hand; sell proceeds land later.
    cash = state.cash
    for symbol in sorted(targets, key=lambda s: targets[s], reverse=True):
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        want_value = int(targets[symbol] * equity)
        gap = want_value - held_value
        if gap <= threshold:
            continue
        spend = min(gap, cash, state.weight_room(symbol))
        if spend <= threshold:
            continue
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": spend,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        cash -= spend

    if any(o["side"] == "sell" for o in orders):
        follow_up = True
    orders_sent += len(orders)
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
