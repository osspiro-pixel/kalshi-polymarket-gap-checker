"""
wallet_backtest.py

Question: if you had copied "suspicious longshot wallets" in the past,
would you have made money?

The trap is LOOK-AHEAD BIAS: picking wallets using information you
wouldn't have had at the time. So we split time at CUTOFF:

  TRAIN (before CUTOFF)  -- find wallets, run the luck test, pick the
                            suspicious ones. Only data from before the cutoff.
  TEST  (after CUTOFF)   -- pretend to copy every longshot those wallets
                            bought. Hold to resolution. Count the money.

Wallets come from big trades in markets that CLOSED before the cutoff --
not from today's leaderboard, because today's leaderboard already knows
who won after the cutoff (that would be cheating).

We also run a BASELINE: copy every longshot from ALL the wallets we found,
not just the suspicious ones. The research says this should lose money
(favorite-longshot bias). The suspicious group has to beat it to mean
anything.

Copying is made realistic-ish: you pay their price + SLIPPAGE (you see the
trade late, the price has moved) + a taker fee.

Run:  python wallet_backtest.py      (keep longshot_wallet_scan.py in the same folder)
Needs: pip install requests
"""

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import longshot_wallet_scan as h

GAMMA = "https://gamma-api.polymarket.com/markets"

TEST_DAYS = 120            # last 120 days = test period
TRAIN_DAYS = 365           # the year before that = train period
TRAIN_MARKETS = 150        # biggest closed markets in train period to mine wallets from
BIG_TRADE_USD = 1000       # trade size that gets a wallet onto the candidate list
LUCK_CUTOFF = 0.01         # "suspicious" = under 1% chance their train record was luck
SLIPPAGE = 0.02            # you pay 2c more than they did
FEE_RATE = 0.05            # Polymarket taker fee rate (varies by category -- check)
COPY_USD = 100             # stake per copied bet

NOW = datetime.now(timezone.utc)
CUTOFF = NOW - timedelta(days=TEST_DAYS)
TRAIN_START = CUTOFF - timedelta(days=TRAIN_DAYS)


def ts_of(p):
    t = h.f(p.get("timestamp"))
    if t > 1e12:
        t /= 1000
    return datetime.fromtimestamp(t, timezone.utc) if t else None


# ----------------------------------------------------------------------
# 1. CANDIDATES from markets that closed in the TRAIN window
# ----------------------------------------------------------------------

def train_markets():
    out, offset = [], 0
    while len(out) < TRAIN_MARKETS and offset < 3000:
        batch = h.get(GAMMA, {
            "closed": True, "limit": 100, "offset": offset,
            "order": "volumeNum", "ascending": False,
            "end_date_min": TRAIN_START.isoformat(),
            "end_date_max": CUTOFF.isoformat(),
        })
        if not batch:
            break
        out += [m for m in batch if m.get("conditionId")]
        offset += 100
        time.sleep(0.1)
    return out[:TRAIN_MARKETS]


def candidate_wallets():
    wallets = {}
    markets = train_markets()
    print(f"   mining {len(markets)} markets that closed "
          f"{TRAIN_START:%Y-%m-%d} to {CUTOFF:%Y-%m-%d}")
    for i, m in enumerate(markets, 1):
        trades = h.get(f"{h.DATA}/trades", {
            "market": m["conditionId"], "limit": 500,
            "filterType": "CASH", "filterAmount": BIG_TRADE_USD,
        })
        for t in trades:
            w = (t.get("proxyWallet") or "").lower()
            if w:
                wallets.setdefault(w, t.get("name") or t.get("pseudonym") or "")
        if i % 25 == 0:
            print(f"   ...{i}/{len(markets)} markets, {len(wallets)} wallets")
        time.sleep(0.1)
    return wallets


# ----------------------------------------------------------------------
# 2. Split each wallet's longshots into TRAIN and TEST
# ----------------------------------------------------------------------

def longshots(wallet):
    train, test = [], []
    for p in h.closed_positions(wallet):
        price = h.f(p.get("avgPrice"))
        stake = price * h.f(p.get("totalBought"))
        when = ts_of(p)
        if not (0 < price < h.LONGSHOT_PRICE and stake >= h.MIN_BET_USD and when):
            continue
        cur = h.f(p.get("curPrice"))
        if cur >= 0.99:
            resolved = 1          # outcome happened
        elif cur <= 0.01:
            resolved = 0          # outcome didn't happen
        else:
            resolved = None       # sold early / not settled -- can't score a hold
        bet = {"price": price, "won": h.f(p.get("realizedPnl")) > 0,
               "resolved": resolved, "asset": p.get("asset") or p.get("conditionId"),
               "title": p.get("title", ""), "when": when}
        if TRAIN_START <= when < CUTOFF:
            train.append(bet)
        elif when >= CUTOFF:
            test.append(bet)
    return train, test


# ----------------------------------------------------------------------
# 3. Simulate copying
# ----------------------------------------------------------------------

def copy_results(bets):
    """Copy each distinct bet once (two wallets buying the same longshot
    = one copy), hold to resolution, after slippage and fees."""
    seen, spent, returned, n, wins = set(), 0.0, 0.0, 0, 0
    for b in bets:
        if b["resolved"] is None or b["asset"] in seen:
            continue
        seen.add(b["asset"])
        price = min(b["price"] + SLIPPAGE, 0.99)
        fee = FEE_RATE * price * (1 - price)          # per share
        shares = COPY_USD / (price + fee)
        spent += COPY_USD
        returned += shares * b["resolved"]
        n += 1
        wins += b["resolved"]
    roi = (returned - spent) / spent if spent else 0
    return {"bets": n, "wins": wins, "spent": spent,
            "profit": returned - spent, "roi": roi}


def show(label, r):
    if not r["bets"]:
        print(f"{label}: no settled bets to copy")
        return
    print(f"{label}: {r['bets']} bets, {r['wins']} won ({r['wins']/r['bets']:.1%}), "
          f"spent ${r['spent']:,.0f}, profit ${r['profit']:+,.0f}, ROI {r['roi']:+.1%}")


# ----------------------------------------------------------------------

def main():
    print(f"[1/3] candidate wallets (train window ends {CUTOFF:%Y-%m-%d})...")
    wallets = candidate_wallets()

    print(f"[2/3] reading history for {len(wallets)} wallets...")
    picked, all_test, picked_test = [], [], []
    for i, (w, name) in enumerate(wallets.items(), 1):
        train, test = longshots(w)
        all_test += test
        if len(train) >= h.MIN_LONGSHOTS:
            luck = h.chance_by_luck([b["price"] for b in train],
                                    sum(b["won"] for b in train))
            if luck < LUCK_CUTOFF:
                picked.append((w, name, len(train), sum(b["won"] for b in train), luck, test))
                picked_test += test
        if i % 25 == 0:
            print(f"   ...{i}/{len(wallets)}  ({len(picked)} suspicious so far)")

    print(f"\n[3/3] results  (copy ${COPY_USD}/bet, +{SLIPPAGE:.0%} slippage, fees)\n")
    print(f"{len(picked)} wallets passed the luck test using TRAIN data only.\n")
    show("SUSPICIOUS wallets, copied in TEST", copy_results(picked_test))
    show("BASELINE (all wallets), copied in TEST", copy_results(all_test))

    print("\nPer wallet (test period):")
    for w, name, n_train, w_train, luck, test in sorted(picked, key=lambda x: x[4]):
        r = copy_results(test)
        print(f"  {name or w[:10]}  train {w_train}/{n_train} (luck {luck:.1e})  ->  "
              f"test {r['wins']}/{r['bets']}, ROI {r['roi']:+.0%}")

    print("\nRead this as: suspicious ROI should beat baseline by a lot, on a")
    print("decent number of bets (50+), before you believe it.")


if __name__ == "__main__":
    main()
