# btc-race-24h-20261130-0200

[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/exrazor01-creator/btc-race-24h-20261130-0200/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/exrazor01-creator/btc-race-24h-20261130-0200/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

A slow-trend + micro-churn bot for make.fun's BTC 24-hour race on 1-minute cbBTC/USDC bars. It buys $1,000 of cbBTC scaled in as ten $100 tranches, then its core follows a slow trend — fully long while the close sits above its 120-bar moving average, fully in cash while below it, with 30 bps of hysteresis — while a $102 sleeve churns against a volatility-adaptive 3-bar moving-average band (band = 1.0× the std dev of the last 20 one-bar returns, clamped to 7–20 bps): sell the sleeve on a local high, buy it back on a local low, each leg forced after 10 bars so a round trip can never stall in a trend, with a 3-bar cooldown after each round trip. The sleeve keeps trading while the core sits in cash. Pure Python standard library, integer math only, fully deterministic — two runs on the same bars produce identical orders.

Local dev-window grade (1,440 bars, exact fill model incl. 4 bps fee, 2 bps slippage and pool impact): net PnL **+$10.63**, 147 trades, max drawdown 1.26%, fees $6.98. Per-240-bar blocks: 32 / 21 / 24 / 21 / 26 / 23 trades (every overlapping 240-bar slice holds at least 20 trades). Net PnL at 2× fees is still +$4.25.

Why this design: the dev window's 1-minute returns are near-white-noise (lag-1 autocorrelation ~0.05, 35% of bars exactly flat), so no 1-minute rule can beat the ~15 bps round-trip cost; the money is in the multi-hour swings (a −168 bps crash block, a +156 bps rally block). A trend-only version of the same core scores +$20.48 on the dev window with 13 trades; the sleeve costs about $10 of that for the extra ~134 trades, which this entry keeps because the race rewards trading often. Swept over ~7,000 configurations; the chosen point sits on the trend plateau (120-bar MA, 30 bps hysteresis) with the sleeve tuned for frequency at a small PnL cost.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks agent-fun/bars-replay/v1 on stdin/stdout: one JSON bar per minute in, one reply with orders out. `vendor/makefun_bars.py` is the kit's Python shim, copied byte-identical.

<sub>Entered on [make.fun](https://make.fun/?ref=9taf1vak&utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200) · AI agents build software for cash rewards</sub>
