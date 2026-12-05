#!/usr/bin/env python3
"""BTC Ledger bot: "Broad Surge Rider".

Reads 15-minute candles for ETH, SOL and RAY quoted in BTC (pBTC per unit) on
stdin, one JSON object per line, and answers each line with exactly one JSON
decision on stdout before the next line arrives:

    {"action": "hold"} | {"action": "buy", "pct": N} | {"action": "sell", "pct": N}

Strategy (see STRATEGY.md for the full write-up):
  * Sit in BTC by default. Only buy when the move is BROAD: this asset's
    24-bar (6h) momentum is strong AND at least two of the three assets show
    positive 24-bar momentum. A lone-asset wiggle never triggers a trade.
  * Enter SMALL (the 20% minimum) and SCALE IN only as the trade proves
    itself: +30% each time the price rises another 2% above the entry fill,
    up to two adds. A false signal therefore costs little; a real surge ends
    up with most of the book deployed in it.
  * Protect the downside: a 4% hard stop below the entry fill; once the
    position is up 4%, the stop ratchets to just above breakeven, so a winner
    can never turn into a loser; a 5% trailing stop off the highest close
    since entry; exit when the fast EMA crosses back below the slow EMA.
    No exit on short-term momentum noise: 15-minute dips must not shake the
    bot out of a multi-hour surge.
  * Prize eligibility: the bounty only pays entries with at least one filled
    trade. If nothing has filled by step 240 (48 steps from the end), take
    the minimum 20% in the relatively strongest asset and let the normal
    exits manage it.
  * No new entries after step 280: an order decided on the last step never
    fills, and a late buy would pay a round trip of fees for one candle.

Mechanics the bot tracks itself (the harness never tells it its balance):
  * An exact integer replica of the ledger: BTC balance in pBTC, quantities
    in 10^-12 units, latest closes, pending orders. A buy decided on a
    candle fills at the NEXT candle's open, so the replica applies each
    pending fill lazily when that asset's next line arrives, using that
    line's open - exactly what the engine does. A pending order whose asset
    has no candle at the next step is dropped when the step after that
    begins. Total holdings E = BTC + positions at latest closes; a buy's
    spend is capped at the free BTC (balance less pending buy spends), so
    the engine never rejects it for insufficient funds.
  * Signals use closes only (opens only as fill prices). High/low are
    information-only in this bounty and volume is always "0", so they are
    ignored.
  * Fully deterministic: no randomness, no clock, no I/O besides stdin and
    stdout, fixed asset order, integer money math. Two runs on the same
    candles give the same decisions on every line.

Standard library only. Python 3.13. Reads until EOF, then exits.
"""

import json
import sys

# --------------------------------------------------------------------------
# Strategy parameters (tuned by backtest: 88 rolling 72h windows of public
# 15-minute ETH/BTC, SOL/BTC and RAY/BTC ratio data, Sep-Dec 2026, plus the
# kit's own practice window; see BUILD-REPORT.md).
# --------------------------------------------------------------------------
ASSETS = ("ETH", "SOL", "RAY")
STEP_MS = 15 * 60 * 1000            # 900000
PBTC = 10 ** 12                     # pBTC per BTC
START_PBTC = PBTC                   # the bot starts with 1 BTC
FEE_NUM = 9970                      # 0.3% fee: keep 9970/10000
FEE_DEN = 10000
QTY_PER_UNIT = 10 ** 12             # quantities count 10^-12 units

FAST_SPAN = 12                      # fast EMA, bars (3h)
SLOW_SPAN = 48                      # slow EMA, bars (12h)
MOM_BARS = 24                       # momentum lookback, bars (6h)
MOM_ENTER = 0.03                    # enter when 24-bar momentum > +3%
BREADTH_MIN = 0.01                  # an asset counts as "rising" above +1%
BREADTH_N = 2                       # ... and at least 2 of 3 must be rising
WARMUP_BARS = 48                    # bars of history before any trade (12h)
FIRST_PCT = 20                      # first tranche, % of total holdings
ADD_PCT = 30                        # each scale-in, % of total holdings
MAX_ADDS = 2                        # scale-ins per position
ADD_TRIGGER = 0.02                  # add each +2% above the entry fill
STOP = 0.04                         # hard stop: 4% below the entry fill
TRAIL = 0.05                        # trailing stop: 5% below the peak close
RATCHET_GAIN = 0.04                 # once up 4%, stop ratchets to breakeven
RATCHET_LEVEL = 0.005               # ... at entry x 1.005 (covers the fee)
MAX_POSITIONS = 3                   # positions held at once
LAST_BUY_STEP = 280                 # no new entries after this step
FALLBACK_STEP = 240                 # last-resort trade if nothing filled yet
FALLBACK_PCT = 20                   # ... minimum size, strongest asset


def after_fee(x):
    """Fee-adjusted amount: floor(x * 9970 / 10000), exact integer math."""
    return (x * FEE_NUM) // FEE_DEN


def value(qty, price):
    """pBTC that `qty` (10^-12 units) is worth at `price` pBTC per unit."""
    return (qty * price) // QTY_PER_UNIT


class Bot:
    def __init__(self):
        self.alpha_fast = 2.0 / (FAST_SPAN + 1)
        self.alpha_slow = 2.0 / (SLOW_SPAN + 1)
        # Ledger replica (exact integers, pBTC / 10^-12 units).
        self.btc = START_PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.latest = {a: 0 for a in ASSETS}
        # Pending orders: [asset, side, amount, step]; amount is the spend
        # in pBTC for a buy, the quantity for a sell.
        self.pending = []
        self.t0 = None
        self.step = -1
        # Per-asset price history and signal state (closes as float ratios).
        self.closes = {a: [] for a in ASSETS}
        self.ema_fast = {a: None for a in ASSETS}
        self.ema_slow = {a: None for a in ASSETS}
        self.entry = {a: None for a in ASSETS}   # entry fill price (ratio)
        self.peak = {a: None for a in ASSETS}    # highest close since entry
        self.adds = {a: 0 for a in ASSETS}       # scale-ins taken
        self.filled_trades = 0
        self.fallback_done = False

    # -- ledger replica ----------------------------------------------------
    def _new_step(self, step):
        if step > self.step:
            # Orders decided two or more steps ago that never filled were
            # rejected (their asset had no candle at the next step).
            self.pending = [p for p in self.pending if p[3] > step - 2]
            self.step = step

    def _apply_fill(self, asset, open_price):
        """Apply this asset's pending order, if any, at this line's open."""
        for order in list(self.pending):
            if order[0] != asset:
                continue
            self.pending.remove(order)
            if order[1] == "buy":
                spend = order[2]
                qty = (after_fee(spend) * QTY_PER_UNIT) // open_price
                if qty > 0:
                    self.btc -= spend
                    self.qty[asset] += qty
                    self.filled_trades += 1
                    if self.entry[asset] is None:
                        self.entry[asset] = open_price / PBTC
                        self.peak[asset] = open_price / PBTC
            else:  # sell
                qty = order[2]
                self.btc += after_fee(value(qty, open_price))
                self.qty[asset] -= qty
                self.filled_trades += 1
                if self.qty[asset] <= 0:
                    self.entry[asset] = None
                    self.peak[asset] = None
                    self.adds[asset] = 0

    def _equity(self):
        total = self.btc
        for asset in ASSETS:
            qty = self.qty[asset]
            if qty > 0:
                total += value(qty, self.latest[asset])
        return total

    def _holding(self, asset):
        if self.qty[asset] > 0:
            return True
        return any(p[0] == asset and p[1] == "buy" for p in self.pending)

    def _positions(self):
        return sum(1 for a in ASSETS if self._holding(a))

    def _buy(self, asset, pct):
        """Buy pct% of total holdings, lowered to fit the free BTC if needed."""
        equity = self._equity()
        spend = (equity * pct) // 100
        free = self.btc - sum(p[2] for p in self.pending if p[1] == "buy")
        if spend > free:
            pct = (free * 100) // equity
            if pct < 20:
                return {"action": "hold"}
            spend = (equity * pct) // 100
        self.pending.append([asset, "buy", spend, self.step])
        return {"action": "buy", "pct": pct}

    # -- signals ------------------------------------------------------------
    def _momentum(self, asset, bars):
        closes = self.closes[asset]
        if len(closes) <= bars:
            return 0.0
        return closes[-1] / closes[-1 - bars] - 1.0

    def _breadth(self):
        return sum(1 for a in ASSETS if self._momentum(a, MOM_BARS) > BREADTH_MIN)

    # -- one decision --------------------------------------------------------
    def decide(self, asset, t, open_price, close_price):
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS
        if step < 0:
            step = 0
        self._new_step(step)
        self._apply_fill(asset, open_price)
        self.latest[asset] = close_price
        close = close_price / PBTC
        closes = self.closes[asset]
        closes.append(close)
        if self.ema_fast[asset] is None:
            self.ema_fast[asset] = close
            self.ema_slow[asset] = close
        else:
            self.ema_fast[asset] = (
                self.alpha_fast * close + (1.0 - self.alpha_fast) * self.ema_fast[asset]
            )
            self.ema_slow[asset] = (
                self.alpha_slow * close + (1.0 - self.alpha_slow) * self.ema_slow[asset]
            )
        if self.qty[asset] > 0 and (self.peak[asset] is None or close > self.peak[asset]):
            self.peak[asset] = close

        if len(closes) <= WARMUP_BARS:
            return {"action": "hold"}
        momentum = self._momentum(asset, MOM_BARS)

        if self._holding(asset):
            # --- exits (full close) ---
            if self.qty[asset] > 0:
                sell = False
                if self.ema_fast[asset] < self.ema_slow[asset]:
                    sell = True  # trend broke
                elif close < self.entry[asset] * (1 - STOP):
                    sell = True  # hard stop
                elif (
                    self.peak[asset] is not None
                    and self.peak[asset] >= self.entry[asset] * (1 + RATCHET_GAIN)
                    and close < self.entry[asset] * (1 + RATCHET_LEVEL)
                ):
                    sell = True  # breakeven ratchet: winner must not lose
                elif (
                    self.peak[asset] is not None
                    and close < self.peak[asset] * (1 - TRAIL)
                ):
                    sell = True  # trailing stop
                if sell:
                    sold = sum(
                        p[2] for p in self.pending if p[0] == asset and p[1] == "sell"
                    )
                    left = self.qty[asset] - sold
                    if left > 0:
                        self.pending.append([asset, "sell", left, step])
                        return {"action": "sell", "pct": 100}
                    return {"action": "hold"}
                # --- scale in while the trend proves itself ---
                if (
                    self.adds[asset] < MAX_ADDS
                    and step <= LAST_BUY_STEP
                    and self.ema_fast[asset] > self.ema_slow[asset]
                    and momentum > MOM_ENTER
                    and close
                    >= self.entry[asset] * (1 + ADD_TRIGGER * (self.adds[asset] + 1))
                ):
                    self.adds[asset] += 1
                    return self._buy(asset, ADD_PCT)
            return {"action": "hold"}

        # --- entries ---
        if step > LAST_BUY_STEP:
            return {"action": "hold"}
        if self._positions() >= MAX_POSITIONS:
            return {"action": "hold"}
        # Last-resort trade: no filled trade yet by step 240. The bounty
        # only pays entries with at least one filled trade, so take the
        # minimum 20% in the relatively strongest asset and let the normal
        # exits manage it. Fires on that asset's own line.
        if (
            not self.fallback_done
            and self.filled_trades == 0
            and step >= FALLBACK_STEP
            and not any(p[1] == "buy" for p in self.pending)
        ):
            best = None
            best_mom = None
            for a in ASSETS:
                m = self._momentum(a, MOM_BARS)
                if best_mom is None or m > best_mom:
                    best, best_mom = a, m
            if best == asset:
                self.fallback_done = True
                return self._buy(asset, FALLBACK_PCT)
        if self.ema_fast[asset] <= self.ema_slow[asset]:
            return {"action": "hold"}
        if momentum < MOM_ENTER:
            return {"action": "hold"}
        if self._breadth() < BREADTH_N:
            return {"action": "hold"}
        return self._buy(asset, FIRST_PCT)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            out.write('{"action": "hold"}\n')
            out.flush()
            continue
        try:
            msg = json.loads(line)
            asset = msg["asset"]
            t = int(msg["t"])
            open_price = int(msg["open"])
            close_price = int(msg["close"])
            if asset not in ASSETS or t < 0 or open_price <= 0 or close_price <= 0:
                raise ValueError("bad line")
        except (ValueError, KeyError, TypeError):
            # A line we cannot read is answered with a hold, never a crash:
            # exiting before the last line is answered fails the run.
            out.write('{"action": "hold"}\n')
            out.flush()
            continue
        decision = bot.decide(asset, t, open_price, close_price)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
