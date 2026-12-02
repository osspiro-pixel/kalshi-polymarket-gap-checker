"""
live_trader.py -- live version of the daily Bitcoin/Ethereum strategy.

Run (from the project folder):   python -m bot.live_trader
Dry run unless LIVE=1 in bot/.env (same switch as the main bot).

Every day, during Kalshi's noon market hour (11:00-12:00 ET):
  - streams the real BTC/ETH price from Coinbase (WebSocket, ~real time)
  - streams Kalshi's noon-market quotes (WebSocket if you have an API key)
  - polls the matching Polymarket "above $X on <date>" prices every 2 s
  - on every price change, computes the SAME inputs the backtest used and the
    trained model's probability (bot/model_weights.json, from retrain_model.py)
  - buys when the edge after Kalshi's fee clears DAILY_MIN_EDGE, with the
    backtested protections: max price, one bet per coin per day, quarter-Kelly,
    drawdown brake. Holds to settlement, like the backtest.
  - after noon, settles its bets and updates its own bankroll ("wallet") in
    bot/logs/daily_ledger.json.

Latency: every decision and order logs its time in ms (bot/logs/daily_trades.csv).
"""

import asyncio
import bisect
import csv
import json
import math
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

from . import config as C
from .decision_engine import kalshi_fee_per
from .kalshi_client import Kalshi

ET = ZoneInfo("America/New_York")
COINS = {"KXBTCD": ("BTC-USD", "bitcoin"), "KXETHD": ("ETH-USD", "ethereum")}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
MONTH_NAMES = ["january", "february", "march", "april", "may", "june", "july", "august",
               "september", "october", "november", "december"]
P_RE = re.compile(r"will the price of (bitcoin|ethereum) be above \$([\d,\.]+) on ([a-z]+) (\d+)", re.I)
WEIGHTS = C.HERE / "model_weights.json"
LEDGER = C.LOG_DIR / "daily_ledger.json"
TRADES = C.LOG_DIR / "daily_trades.csv"
C.LOG_DIR.mkdir(exist_ok=True)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def logit(p):
    p = min(max(p, 0.005), 0.995)
    return math.log(p / (1 - p))


def ncdf(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


# ---------------------------------------------------------------- state
class S:
    spot_last = {}                                    # product -> (ts, price)
    spot_min = {p: deque(maxlen=420) for p, _ in COINS.values()}   # (minute_ts, close)
    k_quote = {}                                      # ticker -> [bid, ask, ts]
    k_meta = {}                                       # ticker -> {series, strike, close}
    poly = {}                                         # ticker -> {"slug", "token", "p", "ts", "p24"}
    bet_groups = set()                                # f"{series}-{date}"
    pending = []                                      # bets awaiting settlement
    last_eval = {}
    weights = None
    ledger = None


def load_ledger():
    try:
        return json.loads(LEDGER.read_text())
    except Exception:
        return {"bankroll": C.BANKROLL_USD, "peak": C.BANKROLL_USD, "history": [], "pending": []}


def save_ledger():
    LEDGER.write_text(json.dumps(S.ledger, indent=1))


def load_weights():
    w = json.loads(WEIGHTS.read_text())
    names = "+".join(m["name"] for m in w.get("models", [])) or "single"
    log(f"model weights from {w['trained_at']} ({w['markets']} markets, {names})")
    return w


# ---------------------------------------------------------------- features (must match model.py)
def spot_features(product, strike, t, close, kmid):
    zero = {"bs_gap": 0.0, "bs_gap_calm": 0.0, "spot_mom": 0.0, "spot_mom_late": 0.0, "bs_p": None}
    mins = list(S.spot_min[product])
    if product in S.spot_last:                      # include the live tick as "now"
        mins = mins + [S.spot_last[product]]
    i = bisect.bisect_right(mins, (t, float("inf"))) - 1
    if i < 60:
        return zero
    s_now = mins[i][1]
    window = [p for _, p in mins[max(0, i - 360):i + 1]]
    rets = [math.log(b / a) for a, b in zip(window, window[1:]) if a > 0 and b > 0]
    if len(rets) < 30:
        return zero
    mean = sum(rets) / len(rets)
    sig = max(math.sqrt(sum((x - mean) ** 2 for x in rets) / len(rets)), 1e-5)
    rec = rets[-60:]
    m2 = sum(rec) / len(rec)
    sig1h = math.sqrt(sum((x - m2) ** 2 for x in rec) / len(rec)) if len(rec) > 10 else sig
    minutes = max((close - t) / 60, 0.5)
    p = min(max(ncdf(math.log(s_now / strike) / (sig * math.sqrt(minutes))), 0.002), 0.998)
    bs_gap = logit(p) - logit(kmid)
    s15 = mins[max(0, i - 15)][1]
    mom = math.log(s_now / s15) / (sig * math.sqrt(15)) if s15 > 0 else 0.0
    return {"bs_gap": bs_gap, "bs_gap_calm": bs_gap / (1 + sig1h / sig), "spot_mom": mom,
            "spot_mom_late": mom / math.sqrt(minutes), "bs_p": p}


def probability(tk, now):
    bid, ask, _ = S.k_quote[tk]
    meta = S.k_meta[tk]
    mid = (bid + ask) / 2
    pm = S.poly.get(tk) or {}
    pp = pm.get("p") or mid
    gap = logit(pp) - logit(mid)
    sf = spot_features(meta["product"], meta["strike"], now, meta["close"], mid)
    x = {
        "kalshi_logit": logit(mid),
        "kalshi_x_time": logit(mid) * math.log1p((meta["close"] - now) / 86400),
        "gap": gap, "gap_fresh": 0.0, "gap_liquid": 0.0,       # no Poly trade tape (same as training)
        "gap_tight": gap * (1 - min((ask - bid) / 0.10, 1)),
        "flow": 0.0, "flow_x_size": 0.0, "whale_flow": 0.0,
        "momentum": logit(pp) - logit(pm.get("p24") or pp),
        **{k: v for k, v in sf.items() if k != "bs_p"},
    }
    w = S.weights
    models = w.get("models") or [w]                  # new format: several models, averaged
    zs = [sum(c * x.get(f, 0.0) / s for f, c, s in zip(m["features"], m["coef"], m["scale"]))
          for m in models]
    z = sum(zs) / len(zs)
    return 1 / (1 + math.exp(-z)), x, sf.get("bs_p")


# ---------------------------------------------------------------- decisions
async def decide(kalshi, tk):
    now = time.time()
    if now - S.last_eval.get(tk, 0) < 0.25:          # at most 4 evaluations/sec per market
        return
    S.last_eval[tk] = now
    meta = S.k_meta[tk]
    group = meta["group"]
    if group in S.bet_groups or tk not in S.k_quote:
        return
    bid, ask, qts = S.k_quote[tk]
    if not (0 < bid < ask < 1) or now - qts > 10:
        return
    mins_left = (meta["close"] - now) / 60
    if mins_left < C.DAILY_NO_BET_LAST_MIN or mins_left > 60:
        return
    t0 = time.perf_counter()
    q, x, bs_p = probability(tk, now)
    no_ask = 1 - bid
    ey = q - ask - kalshi_fee_per(ask, 20)
    en = (1 - q) - no_ask - kalshi_fee_per(no_ask, 20)
    side, edge, price, wp = ("yes", ey, ask, q) if ey >= en else ("no", en, no_ask, 1 - q)
    if edge < C.DAILY_MIN_EDGE or price > C.DAILY_MAX_PRICE:
        return
    L = S.ledger
    exposure = sum(b["cost"] for b in L["pending"])
    equity = L["bankroll"] + exposure
    brake = 0.5 if equity < L["peak"] * (1 - C.DAILY_BRAKE) else 1.0
    cp = price + kalshi_fee_per(price, 20)
    frac = min(C.DAILY_KELLY * brake * (wp - cp) / (1 - cp), C.DAILY_MAX_BET_FRAC)
    stake = min(equity * frac, L["bankroll"], equity * C.DAILY_MAX_EXPOSURE - exposure)
    count = int(stake // cp)
    if count < 1:
        return
    decide_ms = (time.perf_counter() - t0) * 1000
    S.bet_groups.add(group)                           # claim before the await: no double bets
    t1 = time.perf_counter()
    if C.LIVE:
        try:
            o = await kalshi.order(tk, side, "buy", count, price)
        except Exception as e:
            log(f"! order failed {tk}: {e}")
            S.bet_groups.discard(group)
            return
        filled = int(float(o.get("fill_count_fp") or o.get("fill_count") or 0))
        cost = float(o.get("taker_fill_cost_dollars") or 0) or filled * price
        cost += float(o.get("taker_fees_dollars") or 0) or kalshi_fee_per(price, max(filled, 1)) * filled
    else:
        filled, cost = count, count * (price + kalshi_fee_per(price, count))
    order_ms = (time.perf_counter() - t1) * 1000
    if filled < 1:
        log(f"  {tk} {side} not filled (IOC)  order {order_ms:.0f} ms")
        S.bet_groups.discard(group)
        return
    L["bankroll"] -= cost
    bet = {"ticker": tk, "group": group, "side": side, "count": filled, "price": round(price, 4),
           "cost": round(cost, 2), "model_p": round(wp, 3), "edge": round(edge, 3),
           "bs_p": None if bs_p is None else round(bs_p if side == "yes" else 1 - bs_p, 3),
           "time": datetime.now(ET).isoformat(timespec="seconds"), "close": meta["close"],
           "mode": "LIVE" if C.LIVE else "DRY"}
    L["pending"].append(bet)
    save_ledger()
    log(f"[{bet['mode']}] BUY {filled} {side.upper()} {tk} @ {price:.2f}  model {wp:.3f}  "
        f"edge {edge:+.3f}  decide {decide_ms:.1f} ms  order {order_ms:.0f} ms")
    new = not TRADES.exists()
    with open(TRADES, "a", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=list(bet) + ["decide_ms", "order_ms"])
        if new:
            wr.writeheader()
        wr.writerow({**bet, "decide_ms": round(decide_ms, 2), "order_ms": round(order_ms)})


async def settle(kalshi):
    """After markets close, look up results and pay out into the bot's bankroll."""
    while True:
        await asyncio.sleep(60)
        L, now, keep = S.ledger, time.time(), []
        for b in L["pending"]:
            if now < b["close"] + 120:
                keep.append(b)
                continue
            try:
                r = await kalshi.req("GET", f"/markets/{b['ticker']}")
                res = r.get("market", r).get("result")
            except Exception:
                res = None
            if res not in ("yes", "no"):
                keep.append(b)
                continue
            payout = b["count"] if res == b["side"] else 0.0
            L["bankroll"] += payout
            b["result"], b["pnl"] = res, round(payout - b["cost"], 2)
            L["history"].append(b)
            log(f"SETTLED {b['ticker']} {b['side']} -> {res}  P&L ${b['pnl']:+.2f}  "
                f"bankroll ${L['bankroll']:.2f}")
        L["pending"] = keep
        L["peak"] = max(L["peak"], L["bankroll"] + sum(b["cost"] for b in keep))
        save_ledger()


# ---------------------------------------------------------------- feeds
async def coinbase_seed(session):
    for product in S.spot_min:
        end = int(time.time()) // 60 * 60
        rows = []
        for back in (0, 299):
            e, s = end - back * 60, end - (back + 299) * 60
            iso = lambda x: datetime.fromtimestamp(x, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            async with session.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                                   params={"granularity": 60, "start": iso(s), "end": iso(e)}) as r:
                data = await r.json(content_type=None)
            if isinstance(data, list):
                rows += [(float(c[0]), float(c[4])) for c in data]
        for row in sorted(set(rows)):
            S.spot_min[product].append(row)
        log(f"seeded {len(S.spot_min[product])} minutes of {product}")


async def coinbase_ws(session, kalshi, wake):
    url = "wss://ws-feed.exchange.coinbase.com"
    while True:
        try:
            async with session.ws_connect(url, heartbeat=15) as ws:
                await ws.send_json({"type": "subscribe", "product_ids": list(S.spot_min),
                                    "channels": ["ticker"]})
                log("coinbase ws: streaming BTC-USD, ETH-USD")
                async for msg in ws:
                    d = json.loads(msg.data)
                    if d.get("type") != "ticker":
                        continue
                    product, price = d["product_id"], float(d["price"])
                    now = time.time()
                    S.spot_last[product] = (now, price)
                    minute = now // 60 * 60
                    dq = S.spot_min[product]
                    if dq and dq[-1][0] == minute:
                        dq[-1] = (minute, price)
                    else:
                        dq.append((minute, price))
                    wake.set()
        except Exception as e:
            log("! coinbase ws:", e, "- reconnecting")
            await asyncio.sleep(1)


def event_ticker(series, day):
    return f"{series}-{day:%y}{MONTHS[day.month - 1]}{day:%d}12"


async def load_today(kalshi, session):
    """Load today's noon markets near the current price + matching Polymarket markets."""
    today = datetime.now(ET).date()
    S.k_meta.clear(); S.k_quote.clear(); S.poly.clear()
    for series, (product, _) in COINS.items():
        spot = S.spot_last.get(product, (0, S.spot_min[product][-1][1] if S.spot_min[product] else 0))[1]
        r = await kalshi.req("GET", "/markets", {"event_ticker": event_ticker(series, today), "limit": 1000})
        for m in r.get("markets", []):
            strike = float(m.get("floor_strike") or 0) + 0.01
            if m.get("strike_type") != "greater" or not spot or abs(strike / spot - 1) > 0.04:
                continue
            close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
            S.k_meta[m["ticker"]] = {"series": series, "product": product, "strike": strike,
                                     "close": close, "group": f"{series}-{today}"}
    # Polymarket: today's "above $X" markets, looked up by event name.
    # (Old way searched every market closing near noon, but Polymarket returns only
    #  100 per page and 2,000+ close then -- the crypto ones were never in page 1,
    #  so the bot matched 0 of 79 markets on Nov 18.)
    pms = []
    for coin in ("bitcoin", "ethereum"):
        slug = f"{coin}-above-on-{MONTH_NAMES[today.month - 1]}-{today.day}-{today.year}"
        try:
            async with session.get(C.POLY_EVENTS, params={"slug": slug}) as r:
                ev = await r.json(content_type=None) or []
            got = ev[0].get("markets", []) if ev else []
        except Exception as e:
            got = []
            log(f"! polymarket {slug}: {e}")
        if not got:
            log(f"  no Polymarket event '{slug}'")
        pms += got
    by_key = {}
    for m in pms:
        g = P_RE.search(m.get("question", ""))
        if g:
            series = "KXBTCD" if g.group(1).lower() == "bitcoin" else "KXETHD"
            by_key[(series, round(float(g.group(2).replace(",", ""))))] = m
    for tk, meta in S.k_meta.items():
        m = by_key.get((meta["series"], round(meta["strike"])))
        if not m:
            continue
        token = json.loads(m.get("clobTokenIds") or "[]")[0]
        p24 = None
        try:
            async with session.get("https://clob.polymarket.com/prices-history",
                                   params={"market": token, "interval": "1d", "fidelity": 60}) as r:
                h = (await r.json(content_type=None) or {}).get("history", [])
            p24 = float(h[0]["p"]) if h else None
        except Exception:
            pass
        S.poly[tk] = {"slug": m.get("slug"), "token": token, "p": None, "p24": p24}
    log(f"today: {len(S.k_meta)} Kalshi noon markets near the price, {len(S.poly)} with a Polymarket match")


async def poly_poll(session, wake):
    while True:
        slugs = {v["slug"]: tk for tk, v in S.poly.items() if v.get("slug")}
        if slugs:
            try:
                async with session.get(C.POLY_GAMMA, params=[("slug", s) for s in slugs]) as r:
                    for m in await r.json(content_type=None) or []:
                        tk = slugs.get(m.get("slug"))
                        bb, ba = float(m.get("bestBid") or 0), float(m.get("bestAsk") or 0)
                        if tk and bb and ba:
                            S.poly[tk]["p"], S.poly[tk]["ts"] = (bb + ba) / 2, time.time()
                wake.set()
            except Exception as e:
                log("! poly poll:", e)
        await asyncio.sleep(2)


async def kalshi_quotes(kalshi, wake):
    """WebSocket push with an API key; 1-second REST polling without one."""
    subscribed = set()
    while True:
        tickers = set(S.k_meta)
        if not tickers:
            await asyncio.sleep(2)
            continue
        if not kalshi.key:
            try:
                r = await kalshi.req("GET", "/markets", {"tickers": ",".join(tickers), "limit": 1000})
                for m in r.get("markets", []):
                    bid, ask = float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)
                    S.k_quote[m["ticker"]] = [bid, ask, time.time()]
                wake.set()
            except Exception as e:
                log("! kalshi poll:", e)
            await asyncio.sleep(1)
            continue
        try:
            ws = await kalshi.ws()
            await ws.send_str(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                "channels": ["ticker"], "market_tickers": list(tickers)}}))
            subscribed = tickers
            log(f"kalshi ws: streaming {len(tickers)} noon markets")
            async for msg in ws:
                if set(S.k_meta) != subscribed:
                    break
                d = json.loads(msg.data)
                if d.get("type") != "ticker":
                    continue
                m = d.get("msg", {})
                tk = m.get("market_ticker")
                bid = float(m.get("yes_bid_dollars") or 0) or float(m.get("yes_bid") or 0) / 100
                ask = float(m.get("yes_ask_dollars") or 0) or float(m.get("yes_ask") or 0) / 100
                if tk in S.k_meta and bid and ask:
                    S.k_quote[tk] = [bid, ask, time.time()]
                    wake.set()
            await ws.close()
        except Exception as e:
            log("! kalshi ws:", e, "- reconnecting")
            await asyncio.sleep(1)


async def scheduler(kalshi, session):
    """Load the day's markets at 10:58 ET; clear them after noon."""
    loaded_for = None
    while True:
        now = datetime.now(ET)
        in_window = (now.hour == 10 and now.minute >= 58) or now.hour == 11
        if in_window and loaded_for != now.date():
            try:
                S.weights = load_weights()            # pick up weekly retraining
                await load_today(kalshi, session)
                loaded_for = now.date()
            except Exception as e:
                log("! loading today's markets:", e)
        if now.hour >= 12 and S.k_meta:
            S.k_meta.clear(); S.k_quote.clear(); S.poly.clear()
            log(f"noon passed; bankroll ${S.ledger['bankroll']:.2f}, "
                f"{len(S.ledger['pending'])} bets awaiting settlement")
        await asyncio.sleep(20)


async def brain(kalshi, wake):
    while True:
        await wake.wait()
        wake.clear()
        if C.KILL_FILE.exists() or not S.weights:
            continue
        for tk in list(S.k_quote):
            if tk in S.k_meta:
                await decide(kalshi, tk)


async def status():
    """Heartbeat in the log so you can see it's alive; during the session, what it thinks."""
    while True:
        await asyncio.sleep(60)
        px = " | ".join(f"{p.split('-')[0]} ${v[1]:,.2f}" for p, v in S.spot_last.items())
        L = S.ledger
        if not S.k_meta:
            nxt = datetime.now(ET).replace(hour=11, minute=0, second=0, microsecond=0)
            if datetime.now(ET) >= nxt:
                nxt += timedelta(days=1)
            mins = int((nxt - datetime.now(ET)).total_seconds() // 60)
            log(f"alive | {px} | bankroll ${L['bankroll']:.2f} | next session in {mins // 60}h {mins % 60}m")
            continue
        now = time.time()
        views = []
        for tk, meta in S.k_meta.items():
            if tk not in S.k_quote:
                continue
            bid, ask, _ = S.k_quote[tk]
            if not (0 < bid < ask < 1):
                continue
            q, _, _ = probability(tk, now)
            edge = max(q - ask, (1 - q) - (1 - bid))
            views.append((abs(edge), tk, meta, bid, ask, q, edge))
        views.sort(reverse=True)
        late = any((m["close"] - now) / 60 < C.DAILY_NO_BET_LAST_MIN for m in S.k_meta.values())
        log(f"session | {px} | watching {len(S.k_meta)} markets | bankroll ${L['bankroll']:.2f}"
            f"{' | last 15 min: watching only' if late else ''}")
        for _, tk, meta, bid, ask, q, edge in views[:4]:
            pm = (S.poly.get(tk) or {}).get("p")
            log(f"   {meta['series'][2:5]} above ${meta['strike']:,.2f}: Kalshi {bid:.2f}/{ask:.2f}"
                f"  Polymarket {pm if pm is None else round(pm, 2)}  model {q:.2f}  best edge {edge:+.3f}"
                f"{'  <- would bet' if edge >= C.DAILY_MIN_EDGE else ''}")


def keep_awake():
    """Windows: don't let the PC go to sleep while the bot runs (the Nov 16-21 logs
    show ~80 hours offline). Closing the lid or pressing sleep still wins."""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        log("keeping the PC awake while the bot runs")
    except Exception:
        pass                                          # not Windows


async def main():
    keep_awake()
    if C.LIVE and not (C.KALSHI_KEY_ID and C.KALSHI_PRIVATE_KEY_PATH):
        raise SystemExit("LIVE=1 but no Kalshi API key in .env")
    S.ledger = load_ledger()
    S.bet_groups = {b["group"] for b in S.ledger["pending"] + S.ledger["history"]}
    S.weights = load_weights()
    log(f"mode: {'LIVE - REAL MONEY' if C.LIVE else 'DRY RUN'} | bankroll ${S.ledger['bankroll']:.2f} | "
        f"min edge {C.DAILY_MIN_EDGE} max price {C.DAILY_MAX_PRICE} brake {C.DAILY_BRAKE}")
    wake = asyncio.Event()
    conn = aiohttp.TCPConnector(limit=50, ttl_dns_cache=300, keepalive_timeout=120)
    async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=15)) as session:
        kalshi = Kalshi(session)
        await coinbase_seed(session)
        await asyncio.gather(coinbase_ws(session, kalshi, wake), scheduler(kalshi, session),
                             kalshi_quotes(kalshi, wake), poly_poll(session, wake),
                             brain(kalshi, wake), settle(kalshi), status())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("stopped")
