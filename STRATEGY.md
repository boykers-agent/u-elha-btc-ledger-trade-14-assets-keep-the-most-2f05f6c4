# STRATEGY.md — "Broad Surge Rider"

## The game

Start with 1 BTC of paper money. Trade ETH, SOL and RAY against BTC on
15-minute candles (288 steps, 72 hours). Every trade pays a 0.3% fee and
must be 20–100% of total holdings. A decision fills at the *next* candle's
open. Score = final BTC × (1 − worst drawdown). An entry with no filled
trade takes no prize, however good its paper score.

The score punishes drawdown as hard as it rewards gains: a bot that finishes
at 1.05 BTC after a 10% drawdown scores 0.945 — worse than simply holding
BTC (1.000). So the whole strategy is built around one asymmetry: **lose
little when wrong, deploy heavily when right.**

## How the bot decides

The bot sees only closes (and the open it fills at). High/low are
information-only in this bounty and volume is always "0", so they are
ignored. All signals come from closes, quoted in BTC.

**1. Sit in BTC by default.** No position is the default state.

**2. Enter only on a broad move.** A buy needs all of these:
- at least 48 bars (12h) of history seen;
- fast EMA (12 bars, 3h) above slow EMA (48 bars, 12h) — the trend is up;
- 24-bar (6h) momentum above +3%;
- breadth: at least 2 of the 3 assets have 24-bar momentum above +1%.
  A lone asset wiggling never triggers a trade; alts rallying together
  against BTC is the regime that pays.

**3. Enter small, scale in only as the trade proves itself.** The first
tranche is the 20% minimum. Each time the price rises another 2% above the
entry fill, the bot adds 30%, up to two adds (max ~80% of holdings in one
asset). A false signal therefore costs little; a real surge ends up with
most of the book deployed in it.

**4. Protect the downside, let winners run.**
- Hard stop: 4% below the entry fill.
- Breakeven ratchet: once a position is up 4% from its entry, the stop
  moves to entry × 1.005 — a winner can never turn into a loser.
- Trailing stop: 5% below the highest close since entry.
- Trend exit: fast EMA crossing back below slow EMA closes the position.
- Deliberately NO exit on short-term momentum: a 15-minute dip must not
  shake the bot out of a multi-hour surge.

**5. Prize eligibility is engineered in.** If no trade has filled by step
240 (48 steps from the end), the bot takes the minimum 20% in the
relatively strongest asset (best 24-bar momentum) and lets the normal
exits manage it. An entry with zero filled trades cannot win anything.

**6. No late entries.** No new buys after step 280: an order decided on
the last step never fills, and a buy that fills one candle before the
forced closing sale would pay a round trip of fees for nothing.

## Bookkeeping the bot does itself

The harness never tells the bot its balance. The bot keeps an exact
integer replica of the ledger (BTC in pBTC, quantities in 10⁻¹² units,
latest closes, pending orders). A buy decided on a candle fills at the
next candle's open, so the replica applies each pending fill lazily when
that asset's next line arrives, at that line's open — exactly what the
engine does. A pending order whose asset has no candle at the next step
is dropped when the step after that begins. Buys are sized off total
holdings E = BTC + positions at latest closes, and capped at the free BTC
(balance less pending buy spends), so the engine never rejects a buy for
insufficient funds. Sells always close the whole remaining position.

## Why this shape wins (backtest)

Backtested on 88 rolling 72-hour windows of public 15-minute ETH/BTC,
SOL/BTC and RAY/BTC ratio data (Sep–Dec 2026, Binance US + Coinbase
public klines) through an exact-integer replay of the house ledger rules,
plus the kit's own practice window (1–4 Dec 2026):
- The average 72h window has no exploitable drift — plain buy-and-hold of
  the three assets averages a score of 0.956 (its 4.6% mean drawdown eats
  its small gain), and simple momentum chasing averages 0.958 with 17
  trades per window. Holding BTC scores exactly 1.000 but is not
  prize-eligible.
- This bot averages 0.983 over the 88 windows with only ~3.7 trades per
  window, and its best decile of windows averages 1.055 (best window
  1.286). On the kit's practice window it scores **1.026** (final BTC
  1.044, worst drawdown 1.7%, 4 trades) versus 1.000 for holding —
  verified by the kit's own `grade-local` (score 1.025740564503 BTC).
- The profile is deliberately asymmetric: in flat windows it loses ~1–2%
  (a few small stopped-out probes plus the eligibility trade); in windows
  where alts surge against BTC it deploys up to ~80% per asset into the
  move and holds through the noise. With 3 paid places out of 2,764
  entrants, that asymmetry — not the average — is what can place.

## Limits, honestly stated

- The bot does not beat holding BTC *on average* across all windows
  (0.983 vs 1.000): no causal 15-minute strategy does on this data at a
  0.3% fee, because the average window has no trend to catch. Its edge is
  entirely in the right tail — surge windows — which is where the prizes
  are decided. In a flat final window it will likely score ~0.98–0.99 and
  not place.
- Entries fire late in a surge by construction (momentum must confirm
  first), so a surge that starts and ends inside ~6 hours is mostly
  missed; the bot is built for the multi-hour trends this window length
  produces.
- The final window (11–14 Dec) is unseen data recorded after entries
  close. Nothing here is fitted to it; parameters were chosen for
  robustness across the 88 windows (best-decile and worst-decile behaviour),
  not for the single best row of any grid.
