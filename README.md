# Kalshi vs Polymarket Gap Checker

## Where it started

The base idea was simple: the same crypto question trades on both Kalshi and Polymarket, so check whether the two sites disagree on the price. `gap_checker.py` did that and found real gaps on Bitcoin markets. But the gaps weren't free money. The two sites write their contracts differently (different settlement rules and price sources), so a gap often means the bets aren't actually the same bet.

That raised a better question: even if the gap isn't a sure thing, does Polymarket's price, plus the live coin price, tell you when Kalshi is mispriced? This repo is the system built to test that: a model, a backtester on real past markets, and a bot that trades Kalshi's daily Bitcoin and Ethereum noon markets (practice mode by default).

## What's inside

- `gap_checker.py`: the original scanner. Matches markets across both sites and prints gaps after fees.
- `bot/daily_live.py`: the live bot. Streams Kalshi and Coinbase prices, runs the model, sizes bets, and logs everything. Dry run unless `LIVE=1`.
- `daily.py`, `model.py`, `sim.py`: download past markets, build the model, and backtest it walk-forward (trained on the past, tested on months it never saw).
- `train_live.py`: retrains the model weights the live bot uses.
- `whale_watch.py`, `longshot_hunter.py`, `backtest.py`: tools for spotting big or unusually lucky Polymarket wallets.
- `demo_replay.py`: watch the bot trade a past day, minute by minute.
- `connect_wallet.bat` / `bot/connect_wallet.py`: connect your Kalshi account. Paste your API key once, and it checks the login and shows your balance.

## Results so far (Nov 2026)

Short version: no proven edge yet, so the bot stays in practice mode.

| Test | Result |
|---|---|
| Daily noon markets, 1-year backtest (456 markets, walk-forward) | $100 → $95.77 (−4.2%), 102 bets, 42% won |
| Same test, just copying Polymarket's price | $100 → $58.31 (−41.7%) |
| Hourly markets backtest (1,410 markets) | $100 → $92.16 (−7.8%) |
| Forecast accuracy (Brier score, lower is better) | model 0.0723 vs Kalshi 0.0736 vs Polymarket 0.0778 |
| Live practice trading, Nov 16–21 | 1 full session, 2 bets, both won, +$8.33 on $200 (too few bets to mean anything) |

The model is slightly more accurate than Kalshi's own price, but not by enough to beat the spread and fees.

**A bug I caught:** the first version of the daily backtest showed +616%. It was wrong. It could see the coin price 60 seconds into the future, and it treated Polymarket markets with no trades as a real 50/50 price. After fixing both, the result went to about breakeven.

**Fixed after the Nov 16–23 logs:**
- The bot matched 0 Polymarket markets live. Polymarket returns only 100 markets per page and 2,000+ close around noon, so the crypto ones never showed up. It now looks up today's Bitcoin and Ethereum events by name.
- The weekly retrain crashed when the PC was offline. It now stops cleanly and keeps the last model.
- No new bets in the last 15 minutes before noon, where Kalshi prices the 60-second settlement average and the model doesn't. (Not backtested yet.)
- The PC was asleep or offline for about 80 hours that week. The bot now keeps Windows awake while it runs.

## See it work (no keys, no downloads)

`demo_data/` holds a year of real, settled Kalshi noon markets with matched Polymarket and Coinbase prices. One command replays a past trading session minute by minute, then lists every bet from the last 14 days of data:

```
pip install numpy tzdata
python demo_replay.py              # or double-click demo.bat on Windows
python demo_replay.py 2026-11-10   # replay a specific day
```

The model is retrained only on markets that settled before the replayed day, so it never sees the answer. Sample output (full run in `demo_data/sample_output.txt`):

```
5,126 price snapshots from 480 settled Kalshi markets.
Trained on 470 markets that settled before 2026-11-12.

11:11 ET
  BTC above $   72,000   Kalshi 0.56/0.57   Polymarket 0.61   model 0.65   best edge +0.063 on YES   <- BUY 6 YES @ 0.57 ($3.53)
11:16 ET
  ETH above $    2,000   Kalshi 0.77/0.79   Polymarket 0.95   model 0.86   best edge +0.055 on YES   <- BUY 8 YES @ 0.79 ($6.42)

12:00 ET - settlement
  BTC above $72,000: bought YES -> LOST  -3.53
  ETH above $2,000: bought YES -> WON  +1.58

12 bets, 5 won, 5 days with no bet. $100.00 -> $96.32 (-3.68)
```

Those last two weeks were a losing stretch, which is exactly why the bot stays in practice mode.

## Run it

```
pip install -r requirements.txt
python gap_checker.py           # scan for gaps
python daily.py --days 365      # download a year of markets and backtest
python -m bot.connect_wallet     # connect your Kalshi account (or double-click connect_wallet.bat)
python -m bot.daily_live        # practice bot
```

Polymarket's main site isn't open to US traders, so the bot only trades on Kalshi and uses Polymarket as a price signal. Not financial advice.
