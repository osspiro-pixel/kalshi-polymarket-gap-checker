"""
daily_backtest.py -- the same model, on DAILY Bitcoin and Ethereum markets.

  python daily_backtest.py --days 365          (downloads on first run, then cached)
  python daily_backtest.py --days 365 --skip-download   (model only, from cache)

Polymarket: "Will the price of Bitcoin be above $65,000 on November 15?"
            settles on Binance BTC/USDT, 12:00 noon ET.
Kalshi:     "Bitcoin price on Nov 15, 2026?  $65,000 or above", the noon ET
            market, settles on the CF Benchmarks BRTI index.
Same coin, same day, same noon deadline, same level -> one pair.

Kalshi's noon market only exists for ONE HOUR (11:00-12:00 ET), so this is a
last-hour strategy: compare both venues every 5 minutes inside that hour.

Basis risk: Binance BTC/USDT and the BRTI index differ by a few dollars, so a
strike within ~$50 of the final price can settle differently on the two venues.
The model only bets Kalshi, so this matters only for how good Poly's price is
as a signal.

Strikes on the same coin and day all move together, so betting is limited to
ONE bet per coin per day ("group"), and results report independent days.
"""

import argparse
import json
import re
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

try:
    import requests  # noqa: F401
except ImportError:                       # cache-only runs don't need it
    sys.modules["requests"] = types.ModuleType("requests")
import market_simulator as sim  # noqa: E402
import model  # noqa: E402

COINS = {"KXBTCD": "Bitcoin", "KXETHD": "Ethereum", "KXSOLD": "Solana", "KXXRPD": "XRP"}
SERIES_BY_NAME = {"bitcoin": "KXBTCD", "ethereum": "KXETHD", "solana": "KXSOLD", "xrp": "KXXRPD"}
PRODUCT = {"KXBTCD": "BTC-USD", "KXETHD": "ETH-USD", "KXSOLD": "SOL-USD", "KXXRPD": "XRP-USD"}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
P_RE = re.compile(r"will the price of (bitcoin|ethereum|solana|xrp) be above \$([\d,\.]+) on ([a-z]+) (\d+)", re.I)


def strike_key(v):
    """65000, 110, 1.8 -- same key on both venues (Kalshi uses 64999.99 / 1.7999 style)."""
    v = float(v)
    return round(v + (0.01 if v >= 10 else 0.0001), 2)
TAPE_MAX = 1000
MIN_K_VOL = 100


def kalshi_event(series, day):
    """All strikes of the noon-ET market for one coin on one day."""
    ev = f"{series}-{day:%y}{MONTHS[day.month - 1]}{day:%d}12"

    def fn():
        for path in ("/markets", "/historical/markets"):
            r = sim.get(sim.KALSHI + path, {"event_ticker": ev, "limit": 1000}) or {}
            ms = [m for m in r.get("markets", []) if m.get("result") in ("yes", "no")]
            if ms:
                return ms
        return []
    hit = sim.cached(f"kd_{ev}", fn)
    if not hit and sim.get.__name__ != "<lambda>":      # an earlier cache-only run saved "nothing"
        hit = fn()
        if hit:
            (sim.CACHE / f"kd_{ev}.json").write_text(json.dumps(hit), encoding="utf-8")
    return hit


def poly_daily(days):
    end = (sim._time.time() // 86400) * 86400 - 86400
    pm = sim.poly_closed(end - days * 86400, end)
    out = {}
    for m in pm:
        g = P_RE.search(m.get("question", ""))
        if not g or not m.get("endDate"):
            continue
        coin = SERIES_BY_NAME[g.group(1).lower()]
        out[(coin, m["endDate"][:10], round(float(g.group(2).replace(",", "")), 2))] = m
    return out


def kalshi_key(series, m):
    strike = sim.fnum(m.get("floor_strike"))
    if not strike or m.get("strike_type") != "greater":
        return None
    return (series, m["close_time"][:10], strike_key(strike))


def coinbase_minutes(series, close):
    """1-minute Coinbase closes for the 6 hours before a noon settlement."""
    product = PRODUCT[series]
    end = int(close)
    start = end - 6 * 3600 - 300

    def fn():
        out = []
        t = start
        while t < end:
            t2 = min(t + 299 * 60, end)
            r = sim.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                        {"granularity": 60, "start": sim._iso(t), "end": sim._iso(t2)})
            if isinstance(r, list):
                out += [(float(c[0]), float(c[4])) for c in r if len(c) >= 5]
            t = t2
        return sorted(set(out))
    return [tuple(x) for x in sim.cached(f"cb_{product}_{end}", fn)]


def build(days, download=True):
    print("[1/3] Polymarket daily 'above $X' markets...")
    pmap = poly_daily(days)
    dates = sorted({k[1] for k in pmap})
    print(f"      {len(pmap)} markets over {len(dates)} days")

    print("[2/3] Kalshi noon markets for those days...")
    jobs = [(s, datetime.strptime(d, "%Y-%m-%d")) for d in dates for s in COINS]
    pairs = []
    with ThreadPoolExecutor(10) as ex:
        for (s, day), ms in zip(jobs, ex.map(lambda j: kalshi_event(*j), jobs)):
            for m in ms:
                key = kalshi_key(s, m)
                if key and key in pmap and sim.fnum(m.get("volume_fp") or m.get("volume")) >= MIN_K_VOL:
                    m["_series"] = s
                    m["_group"] = f"{s}-{key[1]}"
                    pairs.append((m, pmap[key]))
    print(f"      {len(pairs)} matched pairs on {len({m['_group'] for m, _ in pairs})} coin-days")

    print("[3/3] hourly prices + Polymarket trade tape (cached after first run)...")

    def one(pair):
        k, p = pair
        close = sim._iso_ts(k["close_time"])
        opened = sim._iso_ts(k.get("open_time", "")) or close - 3600
        s, e = opened - 600, close
        candles = sim.kalshi_candles(k, s, e, period=1)      # Kalshi's noon market lives 1 hour
        hist = sim.poly_history(p, s - 3600, e, fidelity=1)  # minute-by-minute
        if not candles or not hist:
            return None
        sim.poly_tape(p, TAPE_MAX)
        spot = coinbase_minutes(k["_series"], close)
        return {"k": k, "p": p, "score": 1.0, "close": close,
                "candles": candles, "hist": hist, "whales": [],
                "spot": spot, "strike": strike_key(sim.fnum(k.get("floor_strike")))}

    data, done = [], 0
    with ThreadPoolExecutor(10) as ex:
        for d in ex.map(one, pairs):
            done += 1
            if d:
                data.append(d)
            if done % 200 == 0:
                print(f"   ...{done}/{len(pairs)}")
    print(f"      {len(data)} pairs with history on both venues")
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--skip-download", action="store_true")
    a = ap.parse_args()
    if a.skip_download:
        sim.get = lambda *x, **k: None
    model.STEP_H = 5 / 60            # look every 5 minutes inside the 1-hour window
    model.END_BUFFER = 120           # last look 2 minutes before settlement
    model.MAX_QUOTE_AGE = 600        # a Kalshi quote older than 10 minutes is stale
    model.MIN_TRAIN_MARKETS = 200
    data = build(a.days)
    if data:
        model.evaluate(data, "daily")


if __name__ == "__main__":
    main()
