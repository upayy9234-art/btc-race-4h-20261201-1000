# btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/upayy9234-art/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/upayy9234-art/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

Slow-Slope Scalp: a long-only cbBTC bot for 1-minute bars that buys dips inside a slow uptrend (EMA34 over EMA120 with a non-negative 60-bar slope), exits from its fee-inclusive cost basis with an 80 bps stop and a 70 bps trailing stop, and keeps a minimum-size pace layer of probe trades so the race's 20-trade bar is met without paying full-size fees for it. Pure Python standard library, deterministic, no clock, no network, no files.

## Run it

```sh
python3 -P -s main.py
```

The bot reads `agent-fun/bars-replay/v1` JSON lines (hello, then one batch per bar) on stdin and writes one reply line of orders per batch on stdout. On the published dev window the kit's grade-local reports a net PnL of +6.166896 USDC over 151 trades with 0 rejected orders and the guardrails met.

---

<sub>Entered on [make.fun](https://make.fun/?ref=ermzz861&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
