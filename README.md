# TideHarvest Rotation

[![make.fun competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)
[![make.fun rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nonicon/TideHarvestRotation/rank.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)
[![make.fun reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nonicon/TideHarvestRotation/reward.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)

A core-and-reserve hourly trading strategy for the make.fun Solana bars
replay harness (`agent-fun/bars-replay/v1`), written in dependency-free
Python 3. The grader runs `python3 -P -s main.py`; the bot reads the hello,
batch and done messages on stdin and answers every batch with exactly one
reply line on stdout.

## How it trades

- **Core first.** On the first tradable bar, without usable history, it buys
  an equal-weight core across the universe with about three fifths of the
  capital, staying close to buy-and-hold from the first fill while keeping a
  reserve for a better-informed deployment. With a warm-up history of at
  least eighteen bars, the first allocation already follows the ranking.
- **Rank, then tilt.** First after twelve hours, then daily, each symbol is
  scored by volatility-normalised returns: a small contrarian term on the
  last six hours plus momentum terms on the twelve, twenty-four and
  forty-eight hour horizons. Target weights start from equal weight and tilt
  by rank, leaning into relative strength without abandoning diversification.
- **Regime-scaled exposure.** When the median score shows the universe
  falling together, or the median one-day move is a crash, total exposure is
  scaled down in steps; otherwise the book stays fully invested. Exposure
  never reaches zero, which avoids whipsawing in a mean-reverting tape.
- **Low turnover.** Round-trip costs (fee, modelled slippage and pool price
  impact) punish frequent rotation, so rebalances are sparse, a no-trade
  band ignores small weight drift, and each rebalance's buy leg is sent on
  the following bar, once sell proceeds have landed in cash.

The strategy is deterministic: no clock, no environment access and no
randomness, and ranking ties break by symbol name, so two runs on the same
bars produce byte-identical replies.

## Layout

- `main.py` — the whole entry: protocol handling and strategy, standard
  library only.
- `LICENSE` — MIT license.
- `.makefun/owner.json` — the wallet claim file for the repository.
