"""
large_wallet_tracker.py

Looks for trades that LOOK like someone knows something.

POLYMARKET (has wallets, because trades are on-chain):
  Pulls big trades in the markets you care about, then checks each wallet.
  A trade gets a suspicion score from these signals:

    BIG        trade is over BIG_TRADE_USD
    FRESH      wallet has very little history (new account, one purpose)
    LONGSHOT   buying an outcome priced under LONGSHOT_PRICE
               (paying 5c for something the crowd thinks won't happen --
                the classic insider pattern, and the opposite of what the
                favorite-longshot research says normal money should do)
    FOCUSED    wallet trades only 1-2 markets total
    HEAVY      this wallet is a big share of recent volume in the market

KALSHI (no wallets in the public feed):
  Only flags unusually large single trades. You can't see who.

Output: whales.csv. Run it daily. Later, once markets settle, check if the
flagged wallets WON. A wallet that keeps winning longshots is a signal;
one big win is usually just luck.

Run:  python large_wallet_tracker.py
Needs: pip install requests
"""

import csv
import os
import time
from collections import defaultdict
from datetime import datetime, timezone

import requests

GAMMA = "https://gamma-api.polymarket.com/markets"
DATA = "https://data-api.polymarket.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"

KEYWORDS = ["bitcoin", "btc", "ethereum", "eth", "solana", "xrp", "crypto"]
# Insider info matters most where someone CAN know early: politics, company
# news, court rulings, awards. Try e.g. ["fed", "rate", "ceo", "trump", "court"].

MARKETS_TO_SCAN = 40         # top Polymarket markets (by volume) matching keywords
BIG_TRADE_USD = 2000         # a trade has to be at least this big to look at
LONGSHOT_PRICE = 0.15
FRESH_MAX_TRADES = 10        # wallet with <= this many past trades = fresh
FOCUSED_MAX_MARKETS = 2
HEAVY_SHARE = 0.25           # wallet did >= 25% of the big-trade volume in a market
KALSHI_BIG_CONTRACTS = 5000  # Kalshi single trade size worth flagging
OUT_FILE = "whales.csv"


def get(url, params=None):
    try:
        r = requests.get(url, params=params, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"   ! {url} failed: {e}")
        return None


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# ----------------------------------------------------------------------
# POLYMARKET
# ----------------------------------------------------------------------

def poly_target_markets():
    out = []
    offset = 0
    while len(out) < MARKETS_TO_SCAN and offset < 2000:
        batch = get(GAMMA, {"limit": 100, "offset": offset, "closed": False,
                            "order": "volumeNum", "ascending": False})
        if not batch:
            break
        for m in batch:
            q = (m.get("question") or "").lower()
            if any(w in q for w in KEYWORDS) and m.get("conditionId"):
                out.append(m)
        offset += 100
        time.sleep(0.05)
    return out[:MARKETS_TO_SCAN]


def poly_big_trades(condition_id):
    """Recent trades in one market, keeping only the big ones."""
    trades = get(f"{DATA}/trades", {
        "market": condition_id, "limit": 500,
        "filterType": "CASH", "filterAmount": BIG_TRADE_USD,
    }) or []
    if isinstance(trades, dict):           # v2-style envelope, just in case
        trades = trades.get("data") or []
    big = []
    for t in trades:
        usd = f(t.get("size")) * f(t.get("price"))
        if usd >= BIG_TRADE_USD:
            t["usd"] = usd
            big.append(t)
    return big


_wallet_cache = {}


def wallet_profile(wallet):
    """How much history does this wallet have, and how spread out is it?"""
    if wallet in _wallet_cache:
        return _wallet_cache[wallet]
    acts = get(f"{DATA}/activity", {"user": wallet, "limit": 500}) or []
    if isinstance(acts, dict):
        acts = acts.get("data") or []
    trades = [a for a in acts if a.get("type") == "TRADE"]
    markets = {a.get("conditionId") for a in trades if a.get("conditionId")}
    stamps = [a.get("timestamp") for a in trades if a.get("timestamp")]
    first = min(stamps) if stamps else None
    if first and first > 1e12:              # milliseconds -> seconds
        first = first / 1000
    age_days = ((time.time() - first) / 86400) if first else None
    prof = {
        "n_trades": len(trades),
        "n_markets": len(markets),
        "age_days": round(age_days, 1) if age_days is not None else None,
        "capped": len(acts) >= 500,         # hit the limit = definitely not fresh
    }
    _wallet_cache[wallet] = prof
    time.sleep(0.05)
    return prof


def scan_polymarket():
    rows = []
    markets = poly_target_markets()
    print(f"   scanning {len(markets)} Polymarket markets")
    for i, m in enumerate(markets, 1):
        cid = m["conditionId"]
        big = poly_big_trades(cid)
        if not big:
            continue

        # who is doing the big-trade volume here?
        by_wallet = defaultdict(float)
        for t in big:
            by_wallet[t.get("proxyWallet")] += t["usd"]
        total = sum(by_wallet.values()) or 1

        for t in big:
            w = t.get("proxyWallet")
            if not w:
                continue
            prof = wallet_profile(w)
            price = f(t.get("price"))
            side = t.get("side", "")
            flags = ["BIG"]
            if not prof["capped"] and prof["n_trades"] <= FRESH_MAX_TRADES:
                flags.append("FRESH")
            if side == "BUY" and price < LONGSHOT_PRICE:
                flags.append("LONGSHOT")
            if not prof["capped"] and prof["n_markets"] <= FOCUSED_MAX_MARKETS:
                flags.append("FOCUSED")
            share = by_wallet[w] / total
            if share >= HEAVY_SHARE:
                flags.append("HEAVY")

            ts = t.get("timestamp")
            if ts and ts > 1e12:
                ts = ts / 1000
            rows.append({
                "venue": "polymarket",
                "market": m.get("question", ""),
                "slug": m.get("slug", ""),
                "wallet": w,
                "trader_name": t.get("name") or t.get("pseudonym") or "",
                "side": side,
                "outcome": t.get("outcome", ""),
                "price": round(price, 4),
                "usd": round(t["usd"], 2),
                "trade_time": datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "",
                "wallet_trades": prof["n_trades"],
                "wallet_markets": prof["n_markets"],
                "wallet_age_days": prof["age_days"],
                "share_of_big_volume": round(share, 3),
                "score": len(flags) - 1,          # BIG is the entry ticket, not a point
                "flags": "|".join(flags),
                "tx": t.get("transactionHash", ""),
            })
        if i % 10 == 0:
            print(f"   ...{i}/{len(markets)} markets")
    return rows


# ----------------------------------------------------------------------
# KALSHI  (no user IDs -- size only)
# ----------------------------------------------------------------------

def scan_kalshi():
    rows = []
    data = get(f"{KALSHI}/markets/trades", {"limit": 1000}) or {}
    for t in data.get("trades", []):
        count = f(t.get("count_fp") or t.get("count"))
        if count < KALSHI_BIG_CONTRACTS:
            continue
        ticker = t.get("ticker", "")
        if not any(w in ticker.lower() for w in ("btc", "eth", "sol", "xrp", "crypto")):
            continue
        yes_price = f(t.get("yes_price_dollars"))
        side = t.get("taker_outcome_side") or t.get("taker_side") or ""
        paid = yes_price if str(side).lower() == "yes" else 1 - yes_price
        flags = ["BIG"]
        if paid < LONGSHOT_PRICE:
            flags.append("LONGSHOT")
        rows.append({
            "venue": "kalshi", "market": ticker, "slug": ticker,
            "wallet": "(hidden)", "trader_name": "",
            "side": "BUY", "outcome": side, "price": round(paid, 4),
            "usd": round(count * paid, 2), "trade_time": t.get("created_time", ""),
            "wallet_trades": "", "wallet_markets": "", "wallet_age_days": "",
            "share_of_big_volume": "", "score": len(flags) - 1,
            "flags": "|".join(flags), "tx": t.get("trade_id", ""),
        })
    return rows


# ----------------------------------------------------------------------

def main():
    print("[1/2] Polymarket big trades + wallet checks...")
    rows = scan_polymarket()
    print("[2/2] Kalshi big trades (anonymous)...")
    rows += scan_kalshi()

    rows.sort(key=lambda r: (r["score"], r["usd"]), reverse=True)

    print(f"\n{len(rows)} big trades found. Most suspicious first:\n")
    for r in rows[:15]:
        if r["score"] == 0:
            break
        print(f"SCORE {r['score']}  {r['flags']}")
        print(f"  {r['venue']}: {r['market']}")
        print(f"  {r['side']} {r['outcome']} @ {r['price']:.3f}   ${r['usd']:,.0f}   {r['trade_time']}")
        if r["venue"] == "polymarket":
            print(f"  wallet {r['wallet']}  ({r['trader_name'] or 'no name'})")
            print(f"  history: {r['wallet_trades']} trades in {r['wallet_markets']} markets, "
                  f"first seen {r['wallet_age_days']} days ago, "
                  f"{r['share_of_big_volume']:.0%} of big volume here")
        print()

    if rows:
        stamp = datetime.now(timezone.utc).isoformat()
        for r in rows:
            r["scanned_at"] = stamp
            r["resolved_outcome"] = ""       # fill in later: did they win?
        new = not os.path.exists(OUT_FILE)
        with open(OUT_FILE, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            if new:
                w.writeheader()
            w.writerows(rows)
        print(f"appended {len(rows)} rows to {OUT_FILE}")


if __name__ == "__main__":
    main()
