# Solana 1H Bar Paper Sprint (Dec 26) — Tideline

make.fun free bounty `u-bryanphan-solana-1h-bar-paper-00ada55c`
(prize $2.06, closes 2026-12-28T00:00:00Z, top 10 paid).

Deterministic paper-trading bot for the `solana-bars-1h` template
(bars-forward-72h, ranked by net_pnl). Paper money only; no network,
no wallet, no real trades.

## Design
Each of the seven long-only names scores on a volatility-scaled blend
of 12-bar momentum and the 6-vs-18-bar EMA gap. The top four positive
scores share an exposure budget set by the whole basket's 12-bar
trend (full book rising, reduced in a mild slide, defensive stub in a
real fall). The book opens as the equal basket for the first twelve
bars while the signal warms up, then tilts. Risk controls: 24% per
name (inside the 25% cap), 96% total cap, 6-point deadband,
rebalance every eighth bar, -9% hard cut per seat with cooldown,
drawdown brake, no fresh seats in the final four bars.

## Variants raced on the synthetic tapes in test_main.py
1. Aggressive (warm-up 8, rebalance 4, deadband 0.04): failed the
   up-regime test (+11.06% vs buy-and-hold +22.69%) — churn ate it.
2. Baseline shape (warm-up 10, rebalance 6, deadband 0.05): passed,
   up +17.09%, range -14.73%.
3. Tideline, low-churn (warm-up 12, rebalance 8, deadband 0.06,
   hard cut -9%): chosen — up +17.71%, down -5.17% (B&H -10.49%),
   rotation +12.53% (B&H +3.19%), crash -3.64% (B&H -5.86%),
   range -12.11%, flat -0.69%, max drawdown 12.6%.

## How to run
```bash
python3 main.py        # NDJSON hello/batch/reply protocol on stdin/stdout
python3 test_main.py   # synthetic regimes + determinism/protocol tests
```
