"""
market_simulator.py -- replay past markets through the bot's REAL brain and risk code.

  python market_simulator.py                 download history (cached) + simulate $100 and $200
  python market_simulator.py --days 60       shorter window
  (re-runs reuse sim_cache/, so after the first download it takes seconds --
   change bot/config.py and run again to test new settings)

Step 1 (download, cached in sim_cache/):
  - Kalshi crypto markets that SETTLED in the window, with their result
  - hourly Kalshi bid/ask history (candlesticks)
  - matching Polymarket markets, their hourly price history
  - big Polymarket trades in those markets, plus each whale wallet's history
    (only activity BEFORE the trade counts -- no peeking at the future)

Step 2 (replay, hour by hour):
  - feed quotes + whale trades into bot.state exactly like the live feeds do
  - bot.decision_engine decides, bot.risk gates entries and fires stop losses
  - buys fill at the ask (+ slippage), sells at the bid, Kalshi fees charged
  - anything still held at the end settles at $1 or $0 from the real result

What this CAN'T simulate (so live will be worse, not better):
  - hourly bars, not tick-by-tick: real entries/stops happen in between
  - Polymarket's history has one price, not bid/ask (spread assumed 2c)
  - fills assume the top of book had enough contracts (fine at $1-20 sizes)
  - smart_wallet branch is OFF: longshot_wallets.csv was built with today's
    knowledge, so using it on past markets would be cheating

Needs: pip install requests aiohttp cryptography   (bot/ folder next to this file)
"""

import argparse
import csv
import json
import math
import time as _time
from pathlib import Path

import requests

import bot.config as C
from bot import decision_engine as brain, risk
from bot.signals import polymarket_price as poly_price, large_trades as whale
from bot.matcher import match
from bot.state import KMarket, PMarket, Position, Quote, State, fnum

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"
CACHE = Path("sim_cache")
CACHE.mkdir(exist_ok=True)

MAX_PAIRS = 600          # matched markets to simulate
MIN_K_VOLUME = 500       # skip dead Kalshi markets
WHALES_PER_MARKET = 25
SLIPPAGE = 0.01          # pay 1c over the ask (hourly bars hide the real path)
POLY_SPREAD = 0.02       # Poly history has no spread; assume this
POLY_VOL_ASSUMED = 50_000  # we can't know Poly's volume AT THE TIME, so assume a modest one
STEP = 3600              # 1 hour


# ======================================================================
# download (cached)
# ======================================================================

def cached(name, fn):
    f = CACHE / (name.replace("/", "_") + ".json")
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    data = fn()
    f.write_text(json.dumps(data), encoding="utf-8")
    return data


def get(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=25)
            if r.status_code == 429:
                _time.sleep(2 + 3 * i)
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == tries - 1:
                print(f"   ! {url.split('/')[-1]} failed: {e}")
    return None


MAX_PAGES = 5            # per series: 1,000 newest settled markets is plenty
THREADS = 10


def _series_markets(st, start, end):
    def fn():
        out = []
        for path in ("/markets", "/historical/markets"):   # older ones move to historical
            cursor = None
            for _ in range(MAX_PAGES):
                p = {"series_ticker": st, "status": "settled", "limit": 200,
                     "min_close_ts": int(start), "max_close_ts": int(end)}
                if cursor:
                    p["cursor"] = cursor
                r = get(KALSHI + path, p) or {}
                for m in r.get("markets", []):
                    if fnum(m.get("volume_fp") or m.get("volume")) >= MIN_K_VOLUME \
                            and m.get("result") in ("yes", "no"):
                        m["_series"] = st
                        out.append(m)
                cursor = r.get("cursor")
                if not cursor or not r.get("markets"):
                    break
            if out:
                break          # found them in /markets, skip historical
        return out
    return cached(f"ks_{st}_{int(start)}_{int(end)}", fn)


def kalshi_settled(start, end):
    from concurrent.futures import ThreadPoolExecutor
    series, cursor = [], None
    while True:
        p = {"limit": 200, **({"cursor": cursor} if cursor else {})}
        r = get(f"{KALSHI}/series", p) or {}
        batch = r.get("series", [])
        series += [s["ticker"] for s in batch if s.get("category") == C.CATEGORY]
        cursor = r.get("cursor")
        if not cursor or not batch:
            break
    print(f"   {len(series)} Kalshi {C.CATEGORY} series")
    out, done = [], 0
    with ThreadPoolExecutor(THREADS) as ex:
        for ms in ex.map(lambda s: _series_markets(s, start, end), series):
            out += ms
            done += 1
            if done % 25 == 0:
                print(f"   ...{done}/{len(series)} series, {len(out)} settled markets")
    return list({m["ticker"]: m for m in out}.values())


def poly_closed(start, end):
    """Crypto-tagged closed events, fetched in 10-day slices so no slice hits
    the API's ~2,000-result offset cap."""
    def fn():
        out = []
        t = start
        while t < end + 7 * 86400:
            t2 = t + 10 * 86400
            offset = 0
            while offset <= 1900:
                r = get("https://gamma-api.polymarket.com/events", {
                    "tag_slug": "crypto", "closed": "true", "limit": 100, "offset": offset,
                    "end_date_min": _iso(t), "end_date_max": _iso(t2)})
                if not r:
                    break
                for ev in r:
                    out += ev.get("markets") or []
                if len(r) < 100:
                    break
                offset += 100
            print(f"      {_iso(t)[:10]}..{_iso(t2)[:10]}: {len(out)} markets so far")
            t = t2
        return list({m["conditionId"]: m for m in out if m.get("conditionId")}.values())
    return cached(f"poly_closed3_{int(start)}_{int(end)}", fn)


def kalshi_candles(m, start, end, period=60):
    def fn():
        p = {"start_ts": int(start), "end_ts": int(end), "period_interval": period}
        for url in (f"{KALSHI}/series/{m['_series']}/markets/{m['ticker']}/candlesticks",
                    f"{KALSHI}/historical/markets/{m['ticker']}/candlesticks"):
            r = get(url, p)
            if r and r.get("candlesticks"):
                return r["candlesticks"]
        return []
    return cached(f"kc_{m['ticker']}" if period == 60 else f"kc{period}m_{m['ticker']}", fn)


def poly_history(pm, start, end, fidelity=60):
    """Hourly Polymarket prices. The API rejects long ranges at hourly detail,
    so try interval=max first, then fall back to 6-day chunks."""
    def fn():
        try:
            token = json.loads(pm.get("clobTokenIds") or "[]")[0]
        except Exception:
            return []
        r = get(f"{CLOB}/prices-history", {"market": token, "interval": "max", "fidelity": fidelity})
        hist = [h for h in (r or {}).get("history", []) if start <= fnum(h.get("t")) <= end]
        if len(hist) > 24 or (fidelity < 60 and len(hist) > 10):
            return hist
        hist, t = [], int(start)
        while t < end:
            t2 = min(t + (6 * 86400 if fidelity >= 60 else 86400), int(end))
            r = get(f"{CLOB}/prices-history", {"market": token, "startTs": t,
                                               "endTs": t2, "fidelity": fidelity}, tries=2)
            hist += (r or {}).get("history", [])
            t = t2
        return hist
    key = f"ph2_{pm['conditionId']}" if fidelity == 60 else f"ph{fidelity}m_{pm['conditionId']}_{int(start)}"
    return cached(key, fn)


def poly_whales(pm):
    def fn():
        r = get(f"{DATA}/trades", {"market": pm["conditionId"], "limit": 500,
                                   "filterType": "CASH", "filterAmount": C.WHALE_MIN_USD})
        if isinstance(r, dict):
            r = r.get("data") or []
        r = sorted(r or [], key=lambda t: -fnum(t.get("size")) * fnum(t.get("price")))
        return r[:WHALES_PER_MARKET]
    return cached(f"wh_{pm['conditionId']}", fn)


def poly_tape(pm, max_trades=3000):
    """Every Polymarket trade in a market (up to max_trades), for volume,
    average size and which side the money is going to."""
    def fn():
        out, offset = [], 0
        while offset < max_trades:
            r = get(f"{DATA}/trades", {"market": pm["conditionId"], "limit": 500,
                                       "offset": offset}, tries=2)
            if isinstance(r, dict):
                r = r.get("data") or []
            if not r:
                break
            out += [{"t": _sec(t.get("timestamp")), "side": t.get("side"),
                     "outcome": t.get("outcome"), "idx": t.get("outcomeIndex"),
                     "size": fnum(t.get("size")), "price": fnum(t.get("price")),
                     "w": (t.get("proxyWallet") or "")[:12]} for t in r]
            if len(r) < 500:
                break
            offset += 500
        return out
    return cached(f"tape_{pm['conditionId']}", fn)


def wallet_acts(wallet):
    def fn():
        r = get(f"{DATA}/activity", {"user": wallet, "limit": 500})
        if isinstance(r, dict):
            r = r.get("data") or []
        return [{"ts": _sec(a.get("timestamp")), "cid": a.get("conditionId")}
                for a in (r or []) if a.get("type") == "TRADE"]
    return cached(f"wa_{wallet}", fn)


def profile_before(acts, ts):
    """Wallet history as it looked at time ts -- nothing after."""
    if len(acts) >= 500 and acts and min(a["ts"] for a in acts) > ts:
        return {"n": 999, "markets": 999, "capped": True}     # too busy to tell: not fresh
    before = [a for a in acts if a["ts"] < ts]
    return {"n": len(before), "markets": len({a["cid"] for a in before}),
            "capped": len(acts) >= 500 and len(before) > 400}


def _sec(t):
    t = fnum(t)
    return t / 1000 if t > 1e12 else t


def _iso(ts):
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(ts))


def _iso_ts(s):
    from datetime import datetime
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def candle_quote(c):
    def close(obj):
        if not isinstance(obj, dict):
            return 0.0
        if obj.get("close_dollars") not in (None, ""):
            return fnum(obj.get("close_dollars"))
        v = fnum(obj.get("close"))          # older candles: dollars ("0.98"), oldest: cents (98)
        return v / 100 if v > 1.0 else v
    bid, ask = close(c.get("yes_bid")), close(c.get("yes_ask"))
    return bid, ask



# ---------------------------------------------------------------- structured match
import re
from datetime import datetime, timedelta, timezone

COINS = {"btc": "BTC", "bitcoin": "BTC", "eth": "ETH", "ethereum": "ETH", "sol": "SOL",
         "solana": "SOL", "xrp": "XRP", "ripple": "XRP", "doge": "DOGE", "dogecoin": "DOGE",
         "bnb": "BNB", "hype": "HYPE", "hyperliquid": "HYPE", "near": "NEAR", "zec": "ZEC",
         "zcash": "ZEC", "ton": "TON", "ada": "ADA", "cardano": "ADA"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul",
                                       "aug", "sep", "oct", "nov", "dec"], 1)}
K_RE = re.compile(r"will (\w+)(?: trimmed mean)? (?:be|reach) (above|below) \$([\d,\.]+) "
                  r"by .*?([a-z]{3})[a-z]* (\d{1,2}),? (\d{4})", re.I)
P_RE = re.compile(r"will (\w+) (reach|dip to) \$([\d,\.]+)(k?) in ([a-z]+)", re.I)


def _lvl(x):
    v = float(str(x).replace(",", ""))
    return float(f"{v:.3g}")          # 3 significant figures: 139999.99 -> 140000, 65 -> 65


def key_kalshi(m):
    g = K_RE.search(m.get("title", ""))
    if not g or g.group(1).lower() not in COINS:
        return None
    mon = MONTHS.get(g.group(4).lower()[:3])
    if not mon:
        return None
    year, day = int(g.group(6)), int(g.group(5))
    if day == 1:                      # "by Dec 1" = the November market
        mon, year = (12, year - 1) if mon == 1 else (mon - 1, year)
    elif day < 28:                    # mid-month deadline: not the same bet as Poly's monthly
        return None
    return (COINS[g.group(1).lower()], "up" if g.group(2).lower() == "above" else "down",
            _lvl(g.group(3)), year, mon)


def key_poly(m):
    g = P_RE.search(m.get("question", ""))
    if not g or g.group(1).lower() not in COINS:
        return None
    mon = MONTHS.get(g.group(5).lower()[:3])
    end = _iso_ts(m.get("endDate", ""))
    if not mon or not end:
        return None
    year = (datetime.fromtimestamp(end, timezone.utc) - timedelta(days=1)).year
    lvl = float(g.group(3).replace(",", "")) * (1000 if g.group(4) else 1)
    return (COINS[g.group(1).lower()], "up" if g.group(2).lower() == "reach" else "down",
            _lvl(lvl), year, mon)


def structured_pairs(kms, pms):
    pk = {}
    for c, m in pms.items():
        k = key_poly(m)
        if k:
            pk.setdefault(k, c)
    out = {}
    for m in kms:
        k = key_kalshi(m)
        if k and k in pk:
            out[m["ticker"]] = (pk[k], 1.0)
    return out


# ======================================================================
# build dataset
# ======================================================================

def build(days):
    end = (_time.time() // 86400) * 86400 - 86400     # whole days, so the cache is reused
    start = end - days * 86400
    print("[1/4] Kalshi settled markets...")
    km = kalshi_settled(start, end)
    print(f"      {len(km)} settled with volume >= {MIN_K_VOLUME}")
    print("[2/4] Polymarket closed markets...")
    pm = {m["conditionId"]: m for m in poly_closed(start, end) if m.get("conditionId")}
    print(f"      {len(pm)} closed crypto markets")

    # structured matching only: coin + direction + level + month must all agree.
    # (word-overlap matching produced false pairs like BTC price vs SHA-256)
    pairs = structured_pairs(km, pm)
    print(f"      {len(pairs)} matched pairs (same coin, direction, level and month)")
    kby = {m["ticker"]: m for m in km}
    pairs = sorted(pairs.items(), key=lambda kv: -fnum(kby[kv[0]].get("volume_fp")
                                                        or kby[kv[0]].get("volume")))[:MAX_PAIRS]
    print(f"      {len(pairs)} matched pairs (max {MAX_PAIRS})")

    print("[3/4] price histories + whale trades (cached after first run)...")
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        tk, (cid, score) = item
        k, p = kby[tk], pm[cid]
        close = _iso_ts(k.get("close_time", "")) or end
        open_ = _iso_ts(k.get("open_time", "")) or close - 30 * 86400
        s, e = max(open_, start - 30 * 86400), close
        candles = kalshi_candles(k, s, e)
        hist = poly_history(p, s, e)
        if not candles or not hist:
            return None
        whales = poly_whales(p)
        for t in whales:
            wallet_acts(t.get("proxyWallet", ""))
        poly_tape(p)
        return {"k": k, "p": p, "score": score, "close": close,
                "candles": candles, "hist": hist, "whales": whales}

    data, done = [], 0
    with ThreadPoolExecutor(THREADS) as ex:
        for d in ex.map(one, pairs):
            done += 1
            if d:
                data.append(d)
            if done % 20 == 0:
                print(f"   ...{done}/{len(pairs)}")
    print(f"      {len(data)} markets have usable history on both venues")
    return data


# ======================================================================
# replay
# ======================================================================

class Clock:
    now = 0.0


def patch_clock():
    _time.time = lambda: Clock.now        # bot modules call time.time(): now it's ours


def run(data, bankroll):
    # scale every dollar limit to the bankroll (config defaults are for $200)
    k = bankroll / 200
    C.BANKROLL_USD = bankroll
    C.MAX_PER_TRADE_USD = 20 * k
    C.MAX_PER_MARKET_USD = 40 * k
    C.MAX_TOTAL_EXPOSURE_USD = 150 * k
    C.MAX_DAILY_LOSS_USD = 40 * k
    C.W_SMART_WALLET = 0.0

    st = State()
    st.day = ""
    def roll_day():                           # use the simulated date, not today's
        d = _time.strftime("%Y-%m-%d", _time.gmtime(Clock.now))
        if d != st.day:
            st.day, st.realized_today = d, 0.0
    st.roll_day = roll_day
    on_price = poly_price.make(st)
    last_k = {}
    cash, trades, preds = bankroll, [], []
    equity_curve, peak, max_dd = [], bankroll, 0.0

    # one global timeline across all markets, hour by hour
    events = []
    for d in data:
        tk, cid = d["k"]["ticker"], d["p"]["conditionId"]
        st.k[tk] = KMarket(tk, d["k"].get("title", ""), d["close"], poly_cid=cid)
        st.p[cid] = PMarket(d["p"].get("slug", ""), cid, d["p"].get("question", ""))
        st.poly_to_k[cid] = tk
        for c in d["candles"]:
            events.append((fnum(c.get("end_period_ts")), 0, "k", tk, c))
        started = False
        for h in sorted(d["hist"], key=lambda h: fnum(h.get("t"))):
            # a new market sits at exactly 0.50 until someone trades: not real information
            if not started and abs(fnum(h.get("p")) - 0.5) < 1e-9:
                continue
            started = True
            events.append((fnum(h.get("t")), 1, "p", cid, h))
        for t in d["whales"]:
            events.append((_sec(t.get("timestamp")), 2, "w", cid, t))
    events.sort(key=lambda e: (e[0], e[1]))
    results = {d["k"]["ticker"]: d["k"]["result"] for d in data}
    pvol = {d["p"]["conditionId"]: POLY_VOL_ASSUMED for d in data}   # no peeking at final volume

    def settle_due(now):
        nonlocal cash
        for tk, pos in list(st.positions.items()):
            if st.k[tk].close_ts and now >= st.k[tk].close_ts:
                won = results[tk] == pos.side
                pay = pos.count * (1.0 if won else 0.0)
                cash += pay
                pnl = pay - pos.count * pos.entry
                st.realized_today += pnl
                trades.append({"time": _iso(now), "ticker": tk, "action": "SETTLE",
                               "side": pos.side, "count": pos.count, "price": 1.0 if won else 0.0,
                               "pnl": round(pnl, 2), "reason": f"settled {results[tk]}",
                               "won": won})
                del st.positions[tk]

    i, n = 0, len(events)
    while i < n:
        bucket = events[i][0] // STEP * STEP + STEP
        Clock.now = bucket
        touched = set()
        while i < n and events[i][0] < bucket:
            _, _, kind, key, ev = events[i]
            i += 1
            if kind == "k":
                bid, ask = candle_quote(ev)
                if bid and ask and ask > bid:
                    q = st.k[key].quote
                    q.yes_bid, q.yes_ask = bid, ask
                    last_k[key] = Clock.now
                    touched.add(key)
            elif kind == "p":
                p = fnum(ev.get("p"))
                if p:
                    st.p[key].quote = Quote(max(p - POLY_SPREAD / 2, 0.001),
                                            min(p + POLY_SPREAD / 2, 0.999), pvol[key], Clock.now)
                    on_price(st.p[key])
                    touched.add(st.poly_to_k[key])
            else:
                acts = wallet_acts(ev.get("proxyWallet", ""))
                ts = _sec(ev.get("timestamp"))
                sig = whale.score_trade(ev, profile_before(acts, ts), st.poly_to_k[key], ts=ts)
                if sig:
                    st.add_signal(sig)
                    touched.add(sig.ticker)

        # a Kalshi quote counts as live for 2 bars after its last candle
        for tk, t in last_k.items():
            if Clock.now - t <= 2 * STEP:
                st.k[tk].quote.ts = Clock.now
        settle_due(Clock.now)
        st.roll_day()

        # exits (same rules as live)
        for pos in list(st.positions.values()):
            reason, bid = risk.exit_reason(st, pos)
            if reason and bid:
                proceeds = pos.count * bid
                cash += proceeds
                pnl = proceeds - pos.count * pos.entry
                st.realized_today += pnl
                trades.append({"time": _iso(Clock.now), "ticker": pos.ticker, "action": "SELL",
                               "side": pos.side, "count": pos.count, "price": bid,
                               "pnl": round(pnl, 2), "reason": reason,
                               "won": results[pos.ticker] == pos.side})
                del st.positions[pos.ticker]

        # entries
        for tk in touched:
            km = st.k[tk]
            if not km.quote.mid or (km.close_ts and Clock.now >= km.close_ts):
                continue
            d = brain.evaluate(st, tk)
            if d.reasons and d.confidence > 0:
                preds.append((d.fair, km.quote.mid, 1 if results[tk] == "yes" else 0))
            if d.action == "PASS":
                continue
            ok, why, count = risk.allow_entry(st, d)
            if not ok:
                continue
            price = min(d.price + SLIPPAGE, 0.99)
            fee = brain.kalshi_fee_per(price, count)
            count = min(count, int(cash // (price + fee)))
            if count < 1:
                continue
            cost = count * (price + fee)
            cash -= cost
            side = "yes" if d.action == "BUY_YES" else "no"
            st.last_entry[tk] = Clock.now
            st.order_times.append(Clock.now)
            held = st.positions.get(tk)
            per = price + fee
            if held:
                held.entry = (held.entry * held.count + per * count) / (held.count + count)
                held.count += count
            else:
                st.positions[tk] = Position(tk, side, count, per, high=price)
            trades.append({"time": _iso(Clock.now), "ticker": tk, "action": "BUY", "side": side,
                           "count": count, "price": round(price, 4), "pnl": "",
                           "reason": f"edge {d.edge:+.3f} conf {d.confidence:.2f} | "
                                     + " | ".join(d.reasons)[:200],
                           "won": results[tk] == side})

        held_value = sum(p.count * (st.k[p.ticker].quote.yes_bid if p.side == "yes"
                                    else st.k[p.ticker].quote.no_bid)
                         for p in st.positions.values())
        eq = cash + held_value
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak else 0)
        equity_curve.append((Clock.now, eq))

    Clock.now = 1e12
    settle_due(Clock.now)
    return cash, trades, preds, max_dd


def brier(pairs, idx):
    return sum((p[idx] - p[2]) ** 2 for p in pairs) / len(pairs) if pairs else float("nan")


def report(bankroll, cash, trades, preds, max_dd):
    buys = [t for t in trades if t["action"] == "BUY"]
    closes = [t for t in trades if t["action"] in ("SELL", "SETTLE")]
    pnl = cash - bankroll
    right = sum(1 for t in buys if t["won"])
    profitable = sum(1 for t in closes if fnum(t["pnl"]) > 0)
    stops = sum(1 for t in closes if "STOP LOSS" in t["reason"])
    lines = [
        f"## ${bankroll} bankroll",
        f"- Final: ${cash:,.2f}  ({pnl:+,.2f}, {pnl / bankroll:+.1%})",
        f"- Max drawdown: {max_dd:.1%}",
        f"- Entries: {len(buys)}",
        f"- Direction accuracy (side bought matched the real result): "
        f"{right}/{len(buys)} = {right / len(buys):.1%}" if buys else "- Direction accuracy: n/a",
        f"- Closed trades in profit: {profitable}/{len(closes)}"
        + (f" = {profitable / len(closes):.1%}" if closes else ""),
        f"- Stop losses hit: {stops}",
    ]
    with open(f"sim_trades_{bankroll}.csv", "w", newline="", encoding="utf-8") as fh:
        if trades:
            w = csv.DictWriter(fh, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    a = ap.parse_args()
    data = build(a.days)
    if not data:
        print("no usable markets -- see messages above")
        return
    print("[4/4] replaying...")
    patch_clock()
    out = [f"# Simulation: {len(data)} markets, last {a.days} days\n"]
    preds = None
    for bankroll in (100, 200):
        cash, trades, preds_b, dd = run(data, bankroll)
        preds = preds or preds_b
        out.append(report(bankroll, cash, trades, preds_b, dd) + "\n")
    out.append("## Is the brain better than the market?\n"
               f"- Brier score, brain fair price: {brier(preds, 0):.4f}\n"
               f"- Brier score, Kalshi mid price: {brier(preds, 1):.4f}\n"
               f"- ({len(preds)} hourly predictions where a branch had a signal)\n"
               "- Lower is better. If the brain isn't lower than Kalshi, the branches add "
               "no information and any profit above is luck.\n")
    text = "\n".join(out)
    Path("sim_report.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    print("wrote sim_report.md, sim_trades_100.csv, sim_trades_200.csv")


if __name__ == "__main__":
    main()
