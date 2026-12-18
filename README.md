# Pump.fun 6H Paper Sprint — graduation-push flow bot

[![bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Deterministic paper-trading bot for the make.fun `pumpfun-replay/v2`
harness (10 SOL paper capital, ranked by net PnL on a fresh 6-hour
Pump.fun window; guardrails: round trips on at least 20 coins, max
drawdown 50%).

## Strategy

Dev-tape analysis showed coins that reach a large real SOL reserve
*fast*, on one-sided buy flow, are the ones that keep going toward
graduation, while slow churn at the same reserve dies. The bot scores
every active curve on reserve velocity (real-reserve growth over the
last ~300 slots), buy/sell flow imbalance from the raw trade events,
price retention versus its peak, and liquidity — with vetoes for
vertical wicks (latency trap), creator dumping, and reserve rollover.
Young low-reserve launches get a small sniper/probe score so the
20-coin guardrail is filled cheaply.

Entries are expressed as 1%-of-reserve slices (the harness per-order
cap) up to a deliberately small seat; adds continue only while the
push score holds. Exits are a tight hard stop (-8%), a trailing stop
that tightens as profit grows, partial profit banks at +70%/+180%, a
no-progress time stop, and immediate flattening on graduation or
reserve collapse. Global size scales down as equity drawdown grows.

All decisions use slot deltas only — no wall time, no randomness — so
two executions on the same tape produce identical order logs.

## Layout

- `main.py` — the bot (strategy + harness wiring)
- `vendor/makefun_bot.py` — the kit's Python SDK, unmodified
