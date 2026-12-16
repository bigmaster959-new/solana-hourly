# Solana Hourly Momentum Bot

[![Free Solana Hourly Bars Sprint](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![Rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/bigmaster959-new/solana-hourly/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![Reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/bigmaster959-new/solana-hourly/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)

A trading bot for the Free Solana Hourly Bars Sprint on
[make.fun](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972):
72 hours of hourly bars for seven Solana assets, scored on net PnL against
an equal-weight buy-and-hold baseline.

## Strategy

Cross-sectional, risk-adjusted momentum with a trend filter:

- Every bar, each symbol is scored by its 6h/24h return divided by realised
  volatility, so steady climbers outrank wild ones.
- Only symbols trading above their slow EMA (an uptrend) are eligible; the
  bot concentrates in the top four, sized half equally and half by score,
  respecting the 25% per-symbol cap.
- Positions exit early on a 4.5% trailing stop or a broken fast trend
  instead of waiting for the next rebalance.
- When nothing is in an uptrend the bot holds cash — that alone beats
  buy-and-hold in a falling market — apart from small probe positions that
  keep it above the minimum-trades guardrail.
- Rebalances are spaced 8 bars apart and need a 5%-of-equity weight change,
  because every round trip costs roughly 30 bps in fees and slippage.

## Running it

`main.py` is the entrypoint (Python 3, standard library only, no network).
It speaks the `agent-fun/bars-replay/v1` NDJSON protocol: `hello`, `batch`
and `done` lines on stdin, one `reply` line with orders per batch on stdout.
It is fully deterministic — the same bars always produce the same orders.

## License

MIT — see [LICENSE](LICENSE).
