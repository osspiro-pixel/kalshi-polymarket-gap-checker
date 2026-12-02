# Kalshi vs. Polymarket: Pricing Model and Practice Bot

Started as `gap_checker.py`, a scanner that found a steady 8 to 9 cent gap between the two sites on Bitcoin markets. The gap wasn't free money, because the two sites settle those contracts differently. That led to the real question: do Polymarket's price and the live coin price tell you when Kalshi is mispriced? This repo is the model, backtester, and practice bot built to test it.

## Project layout

| File | What it does |
|---|---|
| `gap_checker.py` | Original cross-site price gap scanner |
| `model.py` | Pricing model (logistic regression on Kalshi, Polymarket, and live coin features) |
| `daily_backtest.py` | Walk-forward backtest on a year of daily noon markets |
| `market_simulator.py` | Market data download, caching, and trade simulation |
| `retrain_model.py` | Retrains the weights the live bot uses |
| `session_replay.py` | Replays a real past trading session minute by minute |
| `bot/live_trader.py` | Practice trading bot for Kalshi's daily BTC and ETH markets |
| `bot/decision_engine.py`, `bot/risk.py` | Bet decisions, sizing, and limits |
| `bot/signals/` | Signal inputs: Polymarket price, large trades, smart-money wallets |
| `large_wallet_tracker.py`, `longshot_wallet_scan.py`, `wallet_backtest.py` | Polymarket wallet research |

## Backtest (Nov 16, 2025 – Nov 15, 2026)

![Bankroll over one year by model version](docs/backtest_chart.png)

| | V1 Market-only | V2 + Coin price | V3 Blend (current) |
|---|---:|---:|---:|
| Ending bankroll ($100 start) | $139.54 | $121.40 | **$177.81** |
| Bets (won) | 93 (71%) | 124 (51%) | **106 (64%)** |
| Worst drawdown | 19.4% | 30.8% | **24.4%** |
| P&L without best 5 bets | +$13.14 | −$29.21 | **+$26.64** |
| Forecast error (Brier; Kalshi 0.0629) | 0.0620 | 0.0623 | **0.0619** |

Walk-forward: retrained weekly on settled markets only, then traded the next week blind. The edge is thin: most profit came from a handful of bets, and the blend was picked partly on this same year of data. Practice mode only.

## Run it

```
pip install -r requirements.txt
python session_replay.py            # replay a past session (no keys needed)
python daily_backtest.py --days 365 # download a year of markets and backtest
python -m bot.connect_kalshi        # connect a Kalshi account
python -m bot.live_trader           # start the practice bot
```

Polymarket isn't open to US traders, so the bot only trades Kalshi and uses Polymarket as a signal. Not financial advice.
