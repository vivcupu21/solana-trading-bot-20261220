# Hourly Solana Trading Bot

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/vivcupu21/solana-trading-bot-20261220/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/vivcupu21/solana-trading-bot-20261220/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme)

Entry for the make.fun bounty
[Hourly Solana Trading Bot Sprint](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme):
an automated bot that trades $10,000 of paper money across seven Solana
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on hourly bars
replayed from on-chain prices. Nothing is traded for real.

## How it works

`main.py` speaks the `agent-fun/bars-replay/v1` line protocol: it reads a
`hello` line and one `batch` line per hourly bar on stdin, and answers each
batch with a `reply` line carrying its orders. Orders fill at the next
bar's open. Python 3.13, standard library only, no network, deterministic.

Strategy: cross-sectional momentum with a trend and breadth filter.

- Each asset is scored on its 6/12/24-hour returns and fast/slow EMA gap,
  centred on the median asset (relative strength versus an equal-weight
  baseline), penalised for realised volatility and for parabolic
  overextension.
- Capital goes to the strongest few uptrending assets only, at most 24% of
  equity in one name. Total exposure scales with market breadth: broad
  uptrend means nearly fully invested, broad downtrend means mostly cash,
  which is how the bot tries to beat an always-long buy-and-hold baseline
  without shorting or leverage.
- Rebalances run every six bars and only when a target weight differs
  from the current weight by enough to be worth the fee and slippage.
- Protective exits are checked every bar: stop-loss versus position cost,
  trailing give-back from the peak close since entry, an 8-bar rebuy
  cooldown after a stop-out, and a portfolio drawdown guard that halves
  targets past 10% below peak equity and goes to cash past 17% unless
  breadth is strong.

## License

MIT — see [LICENSE](LICENSE).
