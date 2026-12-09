# Pump.fun 6H Paper Sprint Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![Rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/oliversmith74928-oss/pump-fun-paper-sprint-1209/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![Reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/oliversmith74928-oss/pump-fun-paper-sprint-1209/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

Deterministic paper-trading bot for the make.fun `pumpfun-replay` template
(`agent-fun/replay/v2`), written in Python 3.13 with only the standard
library. Paper money only; no real funds are traded.

## Strategy: early-launch lottery

Every new bonding curve is watched from its `CreateEvent`. The bot buys a
small fixed stake (0.05 SOL per coin, one buy only, capped at 1% of the
curve's real SOL reserve) only when the launch is still young and shows
real outside demand:

- age at most 150 slots since creation;
- at least 7 distinct non-creator buyers;
- net buy flow of at least 0.5 SOL (buys minus sells);
- price still within +25% of the create price;
- the creator has not sold.

Exits (whole position, first trigger wins):

- take profit at +30% over cost (including tx fees);
- stop loss at −20% under cost;
- trailing stop: once up +25%, exit on a 15% fall from the best value;
- hard time exit after 250 slots held;
- exit at once if the creator sells while holding;
- exit if no trade hits the coin for 600 slots.

At most 5 open positions. The bot is fully deterministic: no clock, no
randomness, no environment reads; decisions iterate mints in sorted order.

## Run

The grader runs `python3 -P -s main.py` with `PYTHONHASHSEED=0`; the bot
speaks newline-delimited JSON on stdin/stdout (`hello`, `batch`, `done`).
