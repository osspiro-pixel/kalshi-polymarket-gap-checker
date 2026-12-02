"""
session_replay.py -- watch the bot work through a REAL past noon session, minute by minute.

  python session_replay.py              (most recent day in the saved data)
  python session_replay.py 2026-11-13   (a specific day)
  python session_replay.py --export     (rebuild demo_data/ from your own downloaded data)

Works straight after cloning: it uses the real market data saved in demo_data/,
so no API keys or downloads are needed.

Honest setup: the models are trained only on markets that settled BEFORE that day,
exactly like the backtest, then shown the day one step at a time.
"""
import math
import sys
import time
import types
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules["requests"] = types.ModuleType("requests")

import gzip
import json
from pathlib import Path

import model
import market_simulator as sim
import daily_backtest as daily

DEMO_FILE = Path(__file__).resolve().parent / "demo_data" / "noon_markets.json.gz"
EXPORT = "--export" in sys.argv
if EXPORT:
    sys.argv.remove("--export")
NONSTOP = "--nonstop" in sys.argv          # no "press Enter" pauses, no delay
if NONSTOP:
    sys.argv.remove("--nonstop")

ET = ZoneInfo("America/New_York")
SPEED = 0.6            # seconds per 5-minute step in the replay (0 with --nonstop)
sim.get = lambda *a, **k: None
# use the cache window the data was downloaded with (Nov 16, 2026)
_real_time = time.time
sim._time.time = lambda: 1794873600 - 3600
model.STEP_H, model.END_BUFFER, model.MAX_QUOTE_AGE = 5 / 60, 120, 600
model.MIN_EDGE, model.MAX_PRICE = 0.04, 0.85

G, R, Y, B, X = "\033[92m", "\033[91m", "\033[93m", "\033[1m", "\033[0m"
import os
os.system("")            # turn on colors in the Windows console

print(f"{B}Loading a year of real market data...{X}")
if DEMO_FILE.exists() and not EXPORT:
    saved = json.loads(gzip.decompress(DEMO_FILE.read_bytes()))
    rows, STRIKE = saved["rows"], saved["strike"]
else:
    data = daily.build(365)
    rows = [r for d in data for r in model.rows_for(d)]
    STRIKE = {d["k"]["ticker"]: daily.strike_key(d["k"]["floor_strike"]) for d in data}
    if EXPORT:
        DEMO_FILE.parent.mkdir(exist_ok=True)
        keep = ["ticker", "t", "close", "y", "bid", "ask", "poly"] + list(model.FEATURES)
        slim = [{k: (round(v, 6) if isinstance(v, float) else v) for k, v in r.items() if k in keep} for r in rows]
        DEMO_FILE.write_bytes(gzip.compress(json.dumps({"rows": slim, "strike": STRIKE}).encode()))
        print(f"wrote {DEMO_FILE} ({len(slim)} rows, {DEMO_FILE.stat().st_size // 1024} KB)")
        sys.exit()
sim._time.time = _real_time
print(f"{len(rows):,} price snapshots from {len({r['ticker'] for r in rows})} settled Kalshi markets.")
days = sorted({datetime.fromtimestamp(r["close"], timezone.utc).strftime("%Y-%m-%d") for r in rows})
LIST_DAYS = 14


def models_before(start):
    train = [r for r in rows if r["close"] < start]
    ALL = list(model.FEATURES)
    fits = []
    for feats in (list(model.OLD_FEATURES), ALL):
        model.FEATURES = feats
        fits.append((feats, model.fit(*model.matrix(train))))
    model.FEATURES = ALL
    return fits, len({r["ticker"] for r in train})


def prob(fits, r):
    zs = []
    for feats, (b, mu, sd) in fits:
        zs.append(b[0] + sum(bi * (r[f] - m) / s for bi, f, m, s in zip(b[1:], feats, mu, sd)))
    return 1 / (1 + math.exp(-sum(zs) / len(zs)))


def run_day(day, bank, show):
    today = [r for r in rows if datetime.fromtimestamp(r["close"], timezone.utc).strftime("%Y-%m-%d") == day]
    if not today:
        return bank, []
    start = min(r["close"] for r in today) - 3600
    fits, n_train = models_before(start)
    if show:
        print(f"Trained on {n_train} markets that settled before {day}.")
        print(f"\n{B}=== Replaying {day}: Kalshi noon markets, 11:00 to 12:00 ET, bankroll ${bank:.2f} ==={X}\n")
        time.sleep(0 if NONSTOP else 1.5)
    bets = {}
    for t in sorted({r["t"] for r in today}):
        now = [r for r in today if r["t"] == t]
        et = datetime.fromtimestamp(t, timezone.utc).astimezone(ET).strftime("%H:%M")
        if show:
            print(f"{B}{et} ET{X}")
        for r in sorted(now, key=lambda r: r["ticker"]):
            q = prob(fits, r)
            coin = next((c for c in ("BTC", "ETH", "SOL", "XRP") if f"KX{c}D" in r["ticker"]), "?")
            strike = STRIKE.get(r["ticker"], 0.0)
            no_ask = 1 - r["bid"]
            ey = q - r["ask"] - model.kalshi_fee_per(r["ask"], 20)
            en = (1 - q) - no_ask - model.kalshi_fee_per(no_ask, 20)
            side, edge, price = ("YES", ey, r["ask"]) if ey >= en else ("NO", en, no_ask)
            line = (f"  {coin} above ${strike:>9,.{0 if strike >= 100 else 2}f}   Kalshi {r['bid']:.2f}/{r['ask']:.2f}"
                    f"   Polymarket {r['poly']:.2f}   model {q:.2f}   best edge {edge:+.3f} on {side}")
            if edge >= model.MIN_EDGE and price <= model.MAX_PRICE and coin not in bets:
                win_p = q if side == "YES" else 1 - q
                cost_per = price + model.kalshi_fee_per(price, 20)
                frac = min(0.25 * (win_p - cost_per) / (1 - cost_per), 0.10)
                n = max(int(min(bank * frac, 20) // cost_per), 1)
                cost = n * (price + model.kalshi_fee_per(price, n))
                bank -= cost
                bets[coin] = {"day": day, "time": et, "coin": coin, "strike": strike, "side": side,
                              "n": n, "price": price, "cost": cost, "y": r["y"]}
                if show:
                    print(line + f"   {G}{B}<- BUY {n} {side} @ {price:.2f} (${cost:.2f}){X}")
            elif show:
                print(line)
        if show:
            print()
            time.sleep(0 if NONSTOP else SPEED)
    for b in bets.values():
        b["won"] = (b["y"] == 1) == (b["side"] == "YES")
        b["pnl"] = (b["n"] if b["won"] else 0.0) - b["cost"]
        bank += b["cost"] + b["pnl"]
    if show:
        print(f"{B}12:00 ET - settlement{X}")
        for b in bets.values():
            print(f"  {b['coin']} above ${b['strike']:,.{0 if b['strike'] >= 100 else 2}f}: bought {b['side']} -> "
                  f"{(G + 'WON') if b['won'] else (R + 'LOST')}  {b['pnl']:+.2f}{X}")
        if not bets:
            print(f"  {Y}No bet today - no edge cleared the bar. That's normal; most days it sits out.{X}")
        print(f"\n{B}Bankroll after the day: ${bank:.2f}{X}\n")
    return bank, list(bets.values())


recent = days[-LIST_DAYS:]
if len(sys.argv) > 1:
    show_day = sys.argv[1]
else:                                           # most recent day where it actually bet
    show_day = recent[-1]
    for d in reversed(recent):
        if run_day(d, 100.0, False)[1]:
            show_day = d
            break
run_day(show_day, 100.0, True)

if not NONSTOP:
    input(f"Press Enter to see the list of every bet over the last {LIST_DAYS} days...")
print(f"\n{B}=== Every bet, last {LIST_DAYS} days of data, starting with $100 ==={X}")
print(f"{B}{'Date':<11}{'Time':<7}{'Coin':<6}{'Market':<16}{'Bet':<5}{'Qty':>5}{'Price':>7}"
      f"{'Result':>8}{'P&L':>9}{'Bankroll':>11}{X}")
bank, all_bets, no_bet_days = 100.0, [], []
for d in recent:
    bank_before = bank
    bank, bets = run_day(d, bank, False)
    if not bets:
        no_bet_days.append(d)
    running = bank_before
    for b in bets:
        running += b["pnl"]
        color = G if b["won"] else R
        print(f"{b['day']:<11}{b['time']:<7}{b['coin']:<6}{'above $' + format(b['strike'], ',.0f' if b['strike'] >= 100 else ',.2f'):<16}"
              f"{b['side']:<5}{b['n']:>5}{b['price']:>7.2f}{color}{('WON' if b['won'] else 'LOST'):>8}"
              f"{b['pnl']:>+9.2f}{X}{running:>11.2f}")
    all_bets += bets
wins = sum(b["won"] for b in all_bets)
print(f"\n{B}{len(all_bets)} bets, {wins} won, {len(no_bet_days)} days with no bet. "
      f"$100.00 -> ${bank:.2f} ({bank - 100:+.2f}){X}")
print(f"\nReplay any day:  replay_demo.bat {recent[-1]}")
if not NONSTOP:
    input("\nPress Enter to close.")
