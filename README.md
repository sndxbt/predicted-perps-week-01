# Meridian Perpetuals

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/sndxbt/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/sndxbt/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

## About

Meridian Perpetuals is a low-variance trend strategy for the
[predicted-perps-week-01](https://make.fun/c/predicted-perps-week-01)
bounty on make.fun: a seven-day live paper-trading race in USD crypto
perpetuals on [predicted.gg](https://predicted.gg), scored by
MPPM (gamma = 10), where variance is punished far more than raw
return is rewarded and a liquidation floors the score.

## Strategy

- **Universe:** BTC, ETH and SOL USD perpetuals only
  (`<BASE>-PERP.HYPERLIQUID`, asset class `crypto`). No spot fills.
- **Signal:** slow trend. The gap between 60h and 240h EMAs of hourly
  closes is squashed through `tanh` into [-1, 1], so a weak drift
  earns a small position and only a clear trend earns full size.
  Long and short are both traded.
- **Volatility targeting:** each asset's notional budget scales down
  as its recent daily volatility rises above a 2% reference, holding
  portfolio sigma roughly constant instead of notional.
- **Funding awareness:** if perpetual funding would be strongly
  against the intended side, the target is halved rather than paying
  to hold a crowded trade.
- **Risk caps:** at most 4% of equity per asset and 12% gross
  (effective leverage far below 1x, against a 5x venue cap),
  rebalances only on material drift every ~45 minutes, and a 2%
  drawdown from starting equity flattens everything and halts.

## Layout

- `PREDICTED.json` — bind-by-receipt file tying this entry to the
  predicted.gg agent `meridian-perpetuals`.
- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to the
  output directory. Standard library only, offline.
- `bot.py` — the live bot. It reads public Kraken OHLC and Kraken
  Futures funding for prices/signal, trades through the predicted.gg
  API with every order tagged `mf1.<commit8>.<n>`, and keeps its
  monotonic counter in a local state file. The API key is read from a
  local agent file at runtime and is never committed.

## Run

```sh
python3 bot.py --agent-file <agent.json> --commit8 <submitted commit, first 8 hex>
python3 bot.py --agent-file <agent.json> --commit8 <8 hex> --dry-run --once
```

## License

MIT — see [LICENSE](LICENSE).
