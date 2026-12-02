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

## Results (Nov 2026)

| Test | Result |
|---|---|
| 1-year daily backtest, 456 markets | $100 → $95.77 (−4.2%), 102 bets |
| Forecast accuracy (Brier, lower is better) | Model 0.0723 · Kalshi 0.0736 · Polymarket 0.0778 |

Slightly more accurate than Kalshi, not enough to beat fees. No proven edge, so the bot runs in practice mode only.

## Run it

```
pip install -r requirements.txt
python session_replay.py            # replay a past session (no keys needed)
python daily_backtest.py --days 365 # download a year of markets and backtest
python -m bot.connect_kalshi        # connect a Kalshi account
python -m bot.live_trader           # start the practice bot
```

Polymarket isn't open to US traders, so the bot only trades Kalshi and uses Polymarket as a signal. Not financial advice.
