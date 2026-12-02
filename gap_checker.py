"""
gap_checker.py  (v3 -- research-informed)

Pulls live crypto markets from Kalshi and Polymarket, lines up the ones that
look like the same event, and reports the gap between venues -- but now
judged the way the research says you should judge it:

  1. FEES + SPREAD  (Burgi/Deng/Whelan, "Makers and Takers")
     A mid-to-mid gap is not money. The real test is: buy YES on the cheap
     venue at its ASK, buy NO on the other venue at its ASK, pay both taker
     fees. If that total is under $1.00, the profit is locked in.

  2. FAVORITE-LONGSHOT BIAS  (Whelan et al.; Snowberg & Wolfers)
     Cheap contracts (longshots) win less often than their price says, and
     favorites win slightly more often. So a gap where one side is under
     ~15c gets flagged: the "cheap" side may just be the more honest price,
     not a mispricing you can buy.

  3. TIME TO CLOSE  (Whelan et al.; Kalshi Research calibration paper)
     Prices get more accurate as a market nears its close. And money locked
     in a trade for months earns nothing elsewhere. So we show days-to-close
     and an annualized return for any locked-in arb.

  4. VOLUME / PARTICIPATION  (Kalshi Research; "Decomposing Crowd Wisdom")
     More volume and more traders = better calibrated prices. Thin markets
     get a "thin" flag and their gaps are less trustworthy.

  5. CATEGORY  ("Decomposing Crowd Wisdom")
     Calibration depends on the domain. Political markets are chronically
     squeezed toward 50%. If you switch CATEGORY to Politics, keep that
     in mind -- it's a known bias, not noise.

Every comparison still goes to snapshots.csv (now with close dates), so you
can later fill in how each market actually resolved and build your OWN
calibration curve -- which is exactly what these papers did.

Run:  python gap_checker.py
Needs: pip install requests
"""

import csv
import json
import math
import os
import time
from datetime import datetime, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
POLY = "https://gamma-api.polymarket.com/markets"

CATEGORY = "Crypto"          # change to "Politics", "Economics", etc.
MIN_VOLUME = 100             # ignore markets nobody trades
THIN_VOLUME = 5000           # below this, flag the market as "thin"
GAP_THRESHOLD = 0.03         # only print mid gaps bigger than this (3 cents)
LONGSHOT = 0.15              # prices under this (or over 1 - this) = bias zone
CONTRACTS = 100              # trade size used for fee math (fees round up per order)
SNAPSHOT_FILE = "snapshots.csv"

# Fee rates -- CHECK THESE against each venue's current fee page before trusting
# the "net" numbers. Both venues scale fees by P * (1 - P), peaking at 50c.
KALSHI_TAKER_RATE = 0.07     # Kalshi standard taker: 0.07 * C * P * (1-P), rounded up
POLY_TAKER_RATE = 0.072      # Polymarket crypto taker (reported Mar 2026); verify

KEYWORDS = ["bitcoin", "btc", "ethereum", "eth", "solana", "sol",
            "dogecoin", "doge", "xrp", "satoshi", "crypto"]


# ----------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------

def num(m, *keys):
    """First field that exists, as a float. Kalshi moved counts to *_fp
    strings (volume_fp = "1234.00"); old integer fields are going away."""
    for k in keys:
        v = m.get(k)
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return 0.0


def parse_time(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def days_until(dt):
    if not dt:
        return None
    return max((dt - datetime.now(timezone.utc)).total_seconds() / 86400, 0.0)


def kalshi_fee(price, contracts=CONTRACTS):
    """Per-contract taker fee. Kalshi rounds UP to the cent per order."""
    total = KALSHI_TAKER_RATE * contracts * price * (1 - price)
    return math.ceil(total * 100 - 1e-9) / 100 / contracts


def poly_fee(price):
    """Per-contract (per-share) taker fee on Polymarket."""
    return POLY_TAKER_RATE * price * (1 - price)


def bias_zone(price):
    """Favorite-longshot flag for a YES price."""
    if price < LONGSHOT:
        return "longshot"
    if price > 1 - LONGSHOT:
        return "favorite"
    return ""


# ----------------------------------------------------------------------
# KALSHI
# ----------------------------------------------------------------------

def kalshi_series(category):
    """Every series in a category, so we skip the MVE parlay flood."""
    out = []
    cursor = None
    while True:
        params = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        r = requests.get(f"{KALSHI}/series", params=params, timeout=20).json()
        batch = r.get("series", [])
        out += [s for s in batch if s.get("category") == category]
        cursor = r.get("cursor")
        if not cursor or not batch:
            break
    return out


def kalshi_markets(series_list):
    """Walk every series and keep markets with real volume and a live quote."""
    live = []
    dropped = {"no_volume": 0, "no_quote": 0}
    debug_shown = False
    for i, s in enumerate(series_list, 1):
        ticker = s.get("ticker")
        try:
            r = requests.get(
                f"{KALSHI}/markets",
                params={"series_ticker": ticker, "status": "open", "limit": 200},
                timeout=20,
            ).json()
        except Exception as e:
            print(f"   ! {ticker} failed: {e}")
            continue

        for m in r.get("markets", []):
            if not debug_shown:
                print("   field check:", {k: m.get(k) for k in m
                                          if any(x in k for x in ("vol", "bid", "ask", "close"))})
                debug_shown = True

            yes_bid = num(m, "yes_bid_dollars")
            yes_ask = num(m, "yes_ask_dollars")
            # NO ask: use Kalshi's own field if present, else 1 - YES bid
            no_ask = num(m, "no_ask_dollars") or (1 - yes_bid if yes_bid else 0)
            vol = num(m, "volume_fp", "volume")

            if vol < MIN_VOLUME:
                dropped["no_volume"] += 1
                continue
            if yes_ask == 0 or yes_bid == 0:
                dropped["no_quote"] += 1
                continue

            live.append({
                "venue": "kalshi",
                "title": m.get("title", ""),
                "ticker": m.get("ticker"),
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
                "no_ask": no_ask,
                "mid": round((yes_bid + yes_ask) / 2, 4),
                "volume": vol,
                "close": parse_time(m.get("close_time")),
                "rules": (m.get("rules_primary") or "").strip(),
            })

        if i % 25 == 0:
            print(f"   ...{i}/{len(series_list)} series scanned")
        time.sleep(0.05)
    print(f"   dropped: {dropped}")
    return live


# ----------------------------------------------------------------------
# POLYMARKET
# ----------------------------------------------------------------------

def poly_markets():
    """Paginate the gamma API. 100 per page is the real cap."""
    out = []
    offset = 0
    while offset < 2000:
        r = requests.get(
            POLY,
            params={"limit": 100, "offset": offset, "closed": False,
                    "order": "volumeNum", "ascending": False},
            timeout=20,
        ).json()
        if not r:
            break
        out += r
        offset += 100
        time.sleep(0.05)

    live = []
    for m in out:
        q = (m.get("question") or "").lower()
        if not any(w in q for w in KEYWORDS):
            continue
        try:
            prices = json.loads(m.get("outcomePrices") or "[]")
            last = float(prices[0])
        except Exception:
            continue
        vol = float(m.get("volumeNum") or 0)
        if vol < MIN_VOLUME or last <= 0:
            continue
        # real top of book if gamma gives it, else fall back to last price
        yes_bid = num(m, "bestBid") or last
        yes_ask = num(m, "bestAsk") or last
        live.append({
            "venue": "polymarket",
            "title": m.get("question", ""),
            "ticker": m.get("slug", ""),
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "no_ask": round(1 - yes_bid, 4),
            "mid": round((yes_bid + yes_ask) / 2, 4),
            "volume": vol,
            "close": parse_time(m.get("endDate")),
            "rules": (m.get("description") or "").strip(),
        })
    return live


# ----------------------------------------------------------------------
# MATCHING  -- still the weakest part
# ----------------------------------------------------------------------

STOP = {"will", "the", "be", "on", "in", "by", "at", "to", "a", "of", "or",
        "and", "above", "below", "reach", "hit", "price", "market", "any",
        "before", "after", "end", "jan", "january", "dec", "december", "1", "31"}

# words that say WHAT KIND of event it is. Both titles must agree on these.
PRICE_WORDS = {"exceed", "above", "below", "reach", "hit", "dip", "price",
               "close", "high", "low", "between", "range"}


def price_levels(title):
    """Dollar levels in a title, e.g. 'exceed $85,000' -> {85000}. Years excluded."""
    t = title.lower().replace(",", "").replace("$", " $")
    out = set()
    for w in t.split():
        w = w.strip("?.()")
        mult = 1
        if w.endswith("k"):
            w, mult = w[:-1], 1000
        w = w.lstrip("$")
        try:
            v = float(w) * mult
        except ValueError:
            continue
        if 2000 <= v <= 2100 and mult == 1:
            continue  # a year, not a price
        if v >= 100:
            out.add(v)
    return out


def same_kind(k_title, p_title):
    """Reject pairs that share words but are different bets.
    Rule 1: if either title is a price bet, both must be.
    Rule 2: if both name a price level, they must share one."""
    kt, pt = k_title.lower(), p_title.lower()
    k_is_price = bool(price_levels(kt)) or any(w in kt.split() for w in PRICE_WORDS)
    p_is_price = bool(price_levels(pt)) or any(w in pt.split() for w in PRICE_WORDS)
    if k_is_price != p_is_price:
        return False
    kl, pl = price_levels(kt), price_levels(pt)
    if kl and pl and not (kl & pl):
        return False
    return True


def fingerprint(title):
    t = title.lower().replace("$", " ").replace(",", "")
    tokens = {w.strip("?.()") for w in t.split()}
    return {w for w in tokens if w and w not in STOP and len(w) > 1}


def match(kalshi_list, poly_list):
    pairs = []
    for k in kalshi_list:
        kf = fingerprint(k["title"])
        best, best_score = None, 0
        for p in poly_list:
            pf = fingerprint(p["title"])
            if not kf or not pf:
                continue
            if not same_kind(k["title"], p["title"]):
                continue
            score = len(kf & pf) / len(kf | pf)   # Jaccard
            if score > best_score:
                best, best_score = p, score
        if best and best_score >= 0.35:
            pairs.append((k, best, round(best_score, 2)))
    return pairs


# ----------------------------------------------------------------------
# EVALUATION  -- the research-driven part
# ----------------------------------------------------------------------

def evaluate(km, pm):
    """Return the best executable arb between the two venues, after fees."""
    # Option A: YES on Kalshi + NO on Polymarket
    a_cost = (km["yes_ask"] + kalshi_fee(km["yes_ask"])
              + pm["no_ask"] + poly_fee(pm["no_ask"]))
    # Option B: YES on Polymarket + NO on Kalshi
    b_cost = (pm["yes_ask"] + poly_fee(pm["yes_ask"])
              + km["no_ask"] + kalshi_fee(km["no_ask"]))

    if a_cost <= b_cost:
        legs, cost = "YES kalshi + NO poly", a_cost
    else:
        legs, cost = "YES poly + NO kalshi", b_cost

    net = round(1 - cost, 4)                # profit per $1 payout if both resolve same way

    # Use the LATER close date -- that's how long your money is stuck.
    closes = [d for d in (km["close"], pm["close"]) if d]
    days = days_until(max(closes)) if closes else None
    if net > 0 and days and days > 0:
        annual = round((net / cost) * (365 / days), 3)
    else:
        annual = None

    # Mismatched close dates usually mean it's NOT the same event.
    date_gap = None
    if km["close"] and pm["close"]:
        date_gap = round(abs((km["close"] - pm["close"]).total_seconds()) / 86400, 1)

    flags = []
    for venue, m in (("kalshi", km), ("poly", pm)):
        z = bias_zone(m["mid"])
        if z:
            flags.append(f"{venue}-{z}")
        if m["volume"] < THIN_VOLUME:
            flags.append(f"{venue}-thin")
    if date_gap is not None and date_gap > 1:
        flags.append(f"close-dates-differ-{date_gap}d")

    return {
        "legs": legs,
        "cost": round(cost, 4),
        "net": net,
        "days": round(days, 1) if days is not None else None,
        "annual": annual,
        "flags": flags,
    }


# ----------------------------------------------------------------------

def main():
    print(f"[1/4] pulling Kalshi {CATEGORY} series...")
    series = kalshi_series(CATEGORY)
    print(f"      {len(series)} series")

    print("[2/4] pulling tradeable Kalshi markets...")
    k = kalshi_markets(series)
    print(f"      {len(k)} with volume >= {MIN_VOLUME}")

    print("[3/4] pulling Polymarket...")
    p = poly_markets()
    print(f"      {len(p)} crypto markets with volume")

    print("[4/4] matching + evaluating...\n")
    pairs = match(k, p)
    results = [(km, pm, score, evaluate(km, pm)) for km, pm, score in pairs]
    results.sort(key=lambda x: x[3]["net"], reverse=True)   # best real edge first

    stamp = datetime.now(timezone.utc).isoformat()
    rows = []
    shown = locked = 0

    for km, pm, score, ev in results:
        gap = round(km["mid"] - pm["mid"], 4)
        rows.append({
            "timestamp": stamp,
            "kalshi_title": km["title"], "kalshi_ticker": km["ticker"],
            "kalshi_yes_bid": km["yes_bid"], "kalshi_yes_ask": km["yes_ask"],
            "kalshi_volume": km["volume"],
            "kalshi_close": km["close"].isoformat() if km["close"] else "",
            "poly_title": pm["title"], "poly_slug": pm["ticker"],
            "poly_yes_bid": pm["yes_bid"], "poly_yes_ask": pm["yes_ask"],
            "poly_volume": pm["volume"],
            "poly_close": pm["close"].isoformat() if pm["close"] else "",
            "mid_gap": gap, "match_score": score,
            "best_legs": ev["legs"], "total_cost": ev["cost"],
            "net_after_fees": ev["net"], "days_to_close": ev["days"],
            "annualized": ev["annual"], "flags": "|".join(ev["flags"]),
            # fill these in later by hand or with a script, once markets settle:
            "kalshi_outcome": "", "poly_outcome": "",
        })

        if ev["net"] > 0:
            locked += 1
        if abs(gap) < GAP_THRESHOLD and ev["net"] <= 0:
            continue
        shown += 1

        tag = "LOCKED ARB" if ev["net"] > 0 else "gap only (fees/spread eat it)"
        print(f"{tag}   net {ev['net']:+.3f} per $1   mid gap {gap:+.3f}   "
              f"(match {score})")
        print(f"  KALSHI  bid {km['yes_bid']:.3f} / ask {km['yes_ask']:.3f}  "
              f"vol {km['volume']:,.0f}  {km['title']}")
        print(f"  POLY    bid {pm['yes_bid']:.3f} / ask {pm['yes_ask']:.3f}  "
              f"vol {pm['volume']:,.0f}  {pm['title']}")
        print(f"  best legs: {ev['legs']}   cost {ev['cost']:.3f}   "
              f"days to close: {ev['days']}   annualized: {ev['annual']}")
        if ev["flags"]:
            print(f"  FLAGS: {', '.join(ev['flags'])}")
        print(f"  --- kalshi rules: {km['rules'][:220]}")
        print(f"  --- poly rules:   {pm['rules'][:220]}")
        print()

    print(f"{len(pairs)} matched pairs, {shown} shown, "
          f"{locked} with positive net after fees")

    if rows:
        new = not os.path.exists(SNAPSHOT_FILE)
        if not new:
            with open(SNAPSHOT_FILE, encoding="utf-8") as f:
                header = f.readline().strip().split(",")
            if header != list(rows[0].keys()):
                # old v1/v2 file has different columns -- don't mix them
                os.rename(SNAPSHOT_FILE, SNAPSHOT_FILE.replace(".csv", "_old.csv"))
                new = True
                print("   (old snapshots.csv had different columns, renamed to snapshots_old.csv)")
        with open(SNAPSHOT_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            if new:
                w.writeheader()
            w.writerows(rows)
        print(f"appended {len(rows)} rows to {SNAPSHOT_FILE}")


if __name__ == "__main__":
    main()
