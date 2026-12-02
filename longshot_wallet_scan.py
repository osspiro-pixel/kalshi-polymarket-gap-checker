"""
longshot_wallet_scan.py

Finds Polymarket wallets that win longshots more often than luck explains.
You don't have to wait weeks: Polymarket keeps every wallet's settled
positions, so we can check history right now.

How it works:
  1. CANDIDATES  -- pull wallets from Polymarket's leaderboards (several
     categories and time windows), plus any wallets already in whales.csv.
  2. HISTORY     -- for each wallet, pull its closed positions. Each one has
     the average price paid and the realized profit.
  3. LONGSHOTS   -- keep only bets bought under LONGSHOT_PRICE with at least
     MIN_BET_USD at stake.
  4. LUCK TEST   -- if prices were fair, a 10c bet should win 10% of the
     time. We add up what the wallet SHOULD have won by luck, compare to
     what it DID win, and compute the chance of doing this well by luck
     alone. Tiny chance = something other than luck (skill or information).
     This is the same skill-vs-luck idea the Kalshi "Who Calibrates Markets"
     paper uses.

Output: longshot_wallets.csv, sorted most suspicious first.

Run:  python longshot_wallet_scan.py
Needs: pip install requests
"""

import csv
import os
import time

import requests

DATA = "https://data-api.polymarket.com"

LONGSHOT_PRICE = 0.20      # bought at under 20c = longshot
MIN_BET_USD = 200          # ignore tiny lottery tickets
MIN_LONGSHOTS = 5          # need at least this many longshot bets to judge
MAX_POSITIONS = 1000       # closed positions to read per wallet (50 per page)
CATEGORIES = ["OVERALL", "POLITICS", "CRYPTO", "ECONOMICS", "TECH",
              "FINANCE", "CULTURE"]
PERIODS = ["MONTH", "ALL"]
LEADERS_PER_BOARD = 100    # 50 per page
OUT_FILE = "longshot_wallets.csv"


def get(url, params=None):
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, timeout=20)
            if r.status_code == 429:          # rate limited -- back off
                time.sleep(2 + attempt * 3)
                continue
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict):        # v2-style envelope, just in case
                data = data.get("data") or []
            return data
        except Exception as e:
            if attempt == 2:
                print(f"   ! {url} failed: {e}")
    return []


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# ----------------------------------------------------------------------
# 1. CANDIDATE WALLETS
# ----------------------------------------------------------------------

def candidates():
    wallets = {}
    for cat in CATEGORIES:
        for period in PERIODS:
            for offset in range(0, LEADERS_PER_BOARD, 50):
                rows = get(f"{DATA}/v1/leaderboard", {
                    "category": cat, "timePeriod": period, "orderBy": "PNL",
                    "limit": 50, "offset": offset,
                })
                for r in rows:
                    w = (r.get("proxyWallet") or "").lower()
                    if w:
                        wallets.setdefault(w, r.get("userName") or "")
                time.sleep(0.1)
        print(f"   leaderboard {cat}: {len(wallets)} wallets so far")

    # wallets flagged by large_wallet_tracker.py, if you've run it
    if os.path.exists("whales.csv"):
        with open("whales.csv", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                w = (row.get("wallet") or "").lower()
                if w.startswith("0x"):
                    wallets.setdefault(w, row.get("trader_name") or "")
        print(f"   + whales.csv: {len(wallets)} wallets total")
    return wallets


# ----------------------------------------------------------------------
# 2-3. HISTORY + LONGSHOTS
# ----------------------------------------------------------------------

def closed_positions(wallet):
    """Sorted by price paid, cheapest first. This matters: the default sort
    is by profit, which would show us the WINS first and fake a high win rate."""
    out = []
    for offset in range(0, MAX_POSITIONS, 50):
        page = get(f"{DATA}/closed-positions", {
            "user": wallet, "limit": 50, "offset": offset,
            "sortBy": "AVGPRICE", "sortDirection": "ASC",
        })
        if not page:
            break
        out += page
        if len(page) < 50:
            break
        prices = [f(p.get("avgPrice")) for p in page]
        if prices == sorted(prices) and prices[-1] >= LONGSHOT_PRICE:
            break                     # sorted cheapest-first and past longshots: done
        time.sleep(0.1)
    return out


# ----------------------------------------------------------------------
# 4. LUCK TEST
# ----------------------------------------------------------------------

def chance_by_luck(probs, wins):
    """Probability of winning >= `wins` bets if each bet i wins with
    probability probs[i] (i.e. if the prices were fair).
    Exact calculation (Poisson-binomial), built up one bet at a time."""
    dist = [1.0]                      # dist[k] = P(exactly k wins so far)
    for p in probs:
        new = [0.0] * (len(dist) + 1)
        for k, pk in enumerate(dist):
            new[k] += pk * (1 - p)
            new[k + 1] += pk * p
        dist = new
    return sum(dist[wins:])


def analyze(wallet, name):
    positions = closed_positions(wallet)
    longs = []
    for p in positions:
        price = f(p.get("avgPrice"))
        shares = f(p.get("totalBought"))
        stake = price * shares
        if 0 < price < LONGSHOT_PRICE and stake >= MIN_BET_USD:
            longs.append({
                "price": price,
                "stake": stake,
                "pnl": f(p.get("realizedPnl")),
                "won": f(p.get("realizedPnl")) > 0,
                "market": p.get("conditionId"),
                "title": p.get("title", ""),
            })
    if len(longs) < MIN_LONGSHOTS:
        return None

    wins = sum(l["won"] for l in longs)
    expected = sum(l["price"] for l in longs)   # wins you'd expect by pure luck
    luck = chance_by_luck([l["price"] for l in longs], wins)
    best = sorted([l for l in longs if l["won"]], key=lambda l: -l["pnl"])[:3]

    return {
        "wallet": wallet,
        "name": name,
        "closed_positions_read": len(positions),
        "longshot_bets": len(longs),
        "longshot_wins": wins,
        "expected_wins_if_luck": round(expected, 2),
        "win_rate": round(wins / len(longs), 3),
        "avg_price_paid": round(expected / len(longs), 3),
        "chance_by_luck": luck,
        "distinct_markets": len({l["market"] for l in longs}),
        "longshot_profit_usd": round(sum(l["pnl"] for l in longs), 2),
        "biggest_wins": " || ".join(f"{l['title'][:60]} (@{l['price']:.2f}, +${l['pnl']:,.0f})"
                                    for l in best),
        "profile": f"https://polymarket.com/profile/{wallet}",
    }


# ----------------------------------------------------------------------

def main():
    print("[1/2] gathering candidate wallets...")
    wallets = candidates()

    print(f"[2/2] checking {len(wallets)} wallets' settled history...")
    results = []
    for i, (w, name) in enumerate(wallets.items(), 1):
        r = analyze(w, name)
        if r:
            results.append(r)
        if i % 25 == 0:
            print(f"   ...{i}/{len(wallets)}  ({len(results)} with enough longshots)")

    results.sort(key=lambda r: r["chance_by_luck"])

    print(f"\n{len(results)} wallets had {MIN_LONGSHOTS}+ longshot bets. "
          f"Least explainable by luck:\n")
    for r in results[:15]:
        print(f"{r['name'] or r['wallet']}")
        print(f"  {r['longshot_wins']} wins from {r['longshot_bets']} longshots "
              f"(luck says ~{r['expected_wins_if_luck']}), "
              f"avg price {r['avg_price_paid']:.2f}, "
              f"{r['distinct_markets']} markets, "
              f"longshot profit ${r['longshot_profit_usd']:,.0f}")
        print(f"  chance this is luck: {r['chance_by_luck']:.2e}")
        print(f"  best: {r['biggest_wins']}")
        print(f"  {r['profile']}")
        print()

    if results:
        with open(OUT_FILE, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(results[0].keys()))
            w.writeheader()
            w.writerows(results)
        print(f"wrote {len(results)} wallets to {OUT_FILE}")


if __name__ == "__main__":
    main()
