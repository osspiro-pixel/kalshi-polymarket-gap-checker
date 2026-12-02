"""
model.py -- learn the probability of winning from every signal, then test
whether betting on it would have made money. Uses only sim_cache/ (no downloads).

  python model.py --days 365

1. ROWS. For each settled market, every 6 hours: what you could have known
   at that moment (nothing from later).
2. INPUTS per row:
     kalshi_logit   Kalshi's own price (log-odds)
     gap            Polymarket price minus Kalshi price (log-odds)
     gap_fresh      gap x how recently Polymarket actually traded
     gap_liquid     gap x how much money traded on Polymarket in the last day
     spread         Kalshi bid-ask spread
     flow           share of last-24h Poly money buying YES vs NO (-1..+1)
     whale_flow     same, only trades >= $1,000
     avg_size       average Poly trade size, last 24h (log)
     volume         Poly dollar volume, last 24h (log)
     momentum       Poly price change over 24h (log-odds)
     time_left      days until close (log)
3. MODEL. Logistic regression -- one weight per input, learned from past
   markets. Simple on purpose: with a few hundred markets, anything fancier
   memorizes noise.
4. WALK-FORWARD. To score month M, train only on markets that closed before
   M started. The model never sees the answer to anything it bets on.
5. BETTING. Buy when model probability beats the ask + Kalshi fee by
   MIN_EDGE. Quarter-Kelly size, one position per market, hold to settlement.
   Compared against: "trust Polymarket's price" and "trust Kalshi" (no bets).
"""

import argparse
import bisect
import csv
import statistics
import glob
import json
import math
import sys
import types
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np

sys.modules.setdefault("requests", types.ModuleType("requests"))
import market_simulator as sim  # noqa: E402
from bot.decision_engine import kalshi_fee_per  # noqa: E402

STEP_H = 6
END_BUFFER = 3600          # stop looking this many seconds before close
MAX_QUOTE_AGE = 24 * 3600
MIN_EDGE = 0.03
KELLY = 0.25
MAX_BET_FRAC = 0.10          # never more than 10% of bankroll on one market
MAX_EXPOSURE_FRAC = 0.75     # keep 25% cash at all times
MIN_TRAIN_MARKETS = 30
L2 = 1.0
# Only DIRECTIONAL inputs (they point to YES or NO). Things like volume, spread and
# time left can't say which side wins on their own -- given alone they just teach the
# model "NO won a lot last month". So they only enter as multipliers on a direction.
FEATURES = ["kalshi_logit", "kalshi_x_time", "gap", "gap_fresh", "gap_liquid",
            "gap_tight", "flow", "flow_x_size", "whale_flow", "momentum",
            # from the real coin price (Coinbase), when available:
            "bs_gap", "bs_gap_calm", "spot_mom", "spot_mom_late"]
OLD_FEATURES = FEATURES[:10]

# protections (set by callers; defaults = off)
MAX_PRICE = 0.99
BRAKE = None                 # e.g. 0.20 -> half size while 20%+ below the peak
MAX_CONTRACTS = 10_000       # cap per bet: what the order book could realistically fill
MAX_STAKE = 1e9              # cap per bet in dollars


def logit(p):
    p = min(max(p, 0.005), 0.995)
    return math.log(p / (1 - p))


def sigmoid(z):
    return 1 / (1 + np.exp(-z))


# ---------------------------------------------------------------- data
def load(days):
    def kalshi_from_cache(start, end):
        out = []
        for f in glob.glob(f"sim_cache/ks_*_{int(start)}_{int(end)}.json"):
            out += json.load(open(f, encoding="utf-8"))
        return list({m["ticker"]: m for m in out}.values())
    sim.kalshi_settled = kalshi_from_cache
    sim.get = lambda *a, **k: None
    return sim.build(days)


def yes_dir(t):
    """+1 if a Poly trade puts money on YES, -1 on NO."""
    out = (t.get("outcome") or "").lower()
    is_yes = out == "yes" or (out not in ("yes", "no") and str(t.get("idx")) == "0")
    return 1 if is_yes == ((t.get("side") or "").upper() == "BUY") else -1


def ncdf(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def spot_features(spot, strike, t, close, kalshi_mid):
    """Fair probability from the actual coin price: chance the price ends above the
    strike, given where it is now, how volatile it has been, and minutes left."""
    zero = {"bs_gap": 0.0, "bs_gap_calm": 0.0, "spot_mom": 0.0, "spot_mom_late": 0.0, "bs_p": None}
    if not spot or not strike:
        return zero
    # Coinbase stamps each 1-minute candle with its START; its close is only known 60 s
    # later. Use only candles that had fully closed by time t (no peeking).
    i = bisect.bisect_right(spot, (t - 60, float("inf"))) - 1
    if i < 60:
        return zero
    s_now = spot[i][1]
    window = [p for _, p in spot[max(0, i - 360):i + 1]]
    rets = [math.log(b / a) for a, b in zip(window, window[1:]) if a > 0 and b > 0]
    if len(rets) < 30:
        return zero
    sig = max(statistics.pstdev(rets), 1e-5)              # per-minute volatility
    recent = [math.log(b / a) for a, b in zip(window[-61:], window[-60:]) if a > 0 and b > 0]
    sig1h = statistics.pstdev(recent) if len(recent) > 10 else sig
    mins = max((close - t) / 60, 0.5)
    z = math.log(s_now / strike) / (sig * math.sqrt(mins))
    p = min(max(ncdf(z), 0.002), 0.998)
    bs_gap = logit(p) - logit(kalshi_mid)
    s15 = spot[max(0, i - 15)][1]
    mom = math.log(s_now / s15) / (sig * math.sqrt(15)) if s15 > 0 else 0.0
    return {"bs_gap": bs_gap,
            "bs_gap_calm": bs_gap / (1 + sig1h / sig),       # trust it more when the last hour is calm
            "spot_mom": mom,
            "spot_mom_late": mom / math.sqrt(mins),          # momentum matters more near the end
            "bs_p": p}


def rows_for(d):
    k, p = d["k"], d["p"]
    y = 1 if k["result"] == "yes" else 0
    close = d["close"]
    kq = []
    for c in d["candles"]:
        bid, ask = sim.candle_quote(c)
        if bid and ask and ask > bid:
            kq.append((sim.fnum(c.get("end_period_ts")), bid, ask))
    kq.sort()
    ph, started = [], False
    for h in sorted(d["hist"], key=lambda h: sim.fnum(h.get("t"))):
        v = sim.fnum(h.get("p"))
        if not started and abs(v - 0.5) < 1e-9:
            continue
        started = True
        ph.append((sim.fnum(h.get("t")), v))
    tape = sorted(sim.poly_tape(p) or [], key=lambda t: t["t"])
    if not kq or not ph:
        return []

    out = []
    t = max(kq[0][0], ph[0][0])
    ki = pi = ti0 = ti1 = 0
    while t < close - END_BUFFER:
        while ki + 1 < len(kq) and kq[ki + 1][0] <= t:
            ki += 1
        while pi + 1 < len(ph) and ph[pi + 1][0] <= t:
            pi += 1
        _, bid, ask = kq[ki]
        if t - kq[ki][0] > MAX_QUOTE_AGE:      # Kalshi quote too old to trade on
            t += STEP_H * 3600
            continue
        pp = ph[pi][1]
        pp24 = next((v for ts, v in reversed(ph[:pi + 1]) if ts <= t - 86400), ph[0][1])
        while ti1 < len(tape) and tape[ti1]["t"] <= t:
            ti1 += 1
        while ti0 < ti1 and tape[ti0]["t"] < t - 86400:
            ti0 += 1
        win = tape[ti0:ti1]
        usd = [x["size"] * x["price"] for x in win]
        vol = sum(usd)
        flow = sum(u * yes_dir(x) for u, x in zip(usd, win)) / vol if vol else 0.0
        big = [(u, x) for u, x in zip(usd, win) if u >= 1000]
        bvol = sum(u for u, _ in big)
        wflow = sum(u * yes_dir(x) for u, x in big) / bvol if bvol else 0.0
        last_trade = tape[ti1 - 1]["t"] if ti1 else None
        hours_since = (t - last_trade) / 3600 if last_trade else 999
        mid = (bid + ask) / 2
        gap = logit(pp) - logit(mid)
        sf = spot_features(d.get("spot"), d.get("strike"), t, close, mid)
        fresh = math.exp(-hours_since / 12)
        out.append({
            "ticker": k["ticker"], "group": k.get("_group", k["ticker"]),
            "t": t, "close": close, "y": y,
            "bid": bid, "ask": ask, "mid": mid, "poly": pp,
            "kalshi_logit": logit(mid),
            "kalshi_x_time": logit(mid) * math.log1p((close - t) / 86400),
            "gap": gap, "gap_fresh": gap * fresh,
            "gap_liquid": gap * math.log1p(vol) / 10,
            "gap_tight": gap * (1 - min((ask - bid) / 0.10, 1)),
            "flow": flow,
            "flow_x_size": flow * (math.log1p(vol / len(win)) / 8 if win else 0.0),
            "whale_flow": wflow, "momentum": logit(pp) - logit(pp24),
            **sf,
        })
        t += STEP_H * 3600
    return out


# ---------------------------------------------------------------- model
def fit(X, y, w):
    """L2 logistic regression by Newton's method, NO intercept: with every input
    at zero (no information) the model says 50/50 instead of 'NO usually wins'.
    Inputs are scaled but not centered, for the same reason."""
    mu, sd = np.zeros(X.shape[1]), np.sqrt((X ** 2).mean(0)) + 1e-9
    Z = np.hstack([np.zeros((len(X), 1)), (X - mu) / sd])
    b = np.zeros(Z.shape[1])
    reg = np.full(Z.shape[1], L2)
    reg[0] = 1e9                     # pins the intercept at 0
    for _ in range(50):
        p = sigmoid(Z @ b)
        g = Z.T @ (w * (p - y)) + reg * b
        H = (Z * (w * p * (1 - p))[:, None]).T @ Z + np.diag(reg)
        step = np.linalg.solve(H, g)
        b -= step
        if np.abs(step).max() < 1e-8:
            break
    return b, mu, sd


def predict(model, X):
    b, mu, sd = model
    return sigmoid(b[0] + ((X - mu) / sd) @ b[1:])


def matrix(rows):
    X = np.array([[r[f] for f in FEATURES] for r in rows], dtype=float)
    y = np.array([r["y"] for r in rows], dtype=float)
    n = defaultdict(int)
    for r in rows:
        n[r["ticker"]] += 1
    w = np.array([1.0 / n[r["ticker"]] for r in rows])     # each market counts once
    return X, y, w


def month_of(ts):
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.year * 12 + d.month - 1


# ---------------------------------------------------------------- betting
def simulate(rows, prob_key, bankroll):
    cash, held, bets, bet_groups = bankroll, {}, [], set()
    peak = bankroll
    events = sorted(rows, key=lambda r: r["t"])
    closes = sorted({(r["close"], r["ticker"]) for r in rows})
    ci = 0
    for r in events:
        while ci < len(closes) and closes[ci][0] <= r["t"]:     # settle what closed
            tk = closes[ci][1]
            if tk in held:
                b = held.pop(tk)
                b["payout"] = b["count"] if b["won"] else 0.0
                cash += b["payout"]
            ci += 1
        if r["group"] in bet_groups:
            continue
        q = r[prob_key]
        yes_cost = r["ask"] + kalshi_fee_per(r["ask"], 20)
        no_ask = 1 - r["bid"]
        no_cost = no_ask + kalshi_fee_per(no_ask, 20)
        side, edge, price, win_p = (("yes", q - yes_cost, r["ask"], q) if q - yes_cost >= (1 - q) - no_cost
                                    else ("no", (1 - q) - no_cost, no_ask, 1 - q))
        if edge < MIN_EDGE or price > MAX_PRICE:
            continue
        equity = cash + sum(b["cost"] for b in held.values())
        exposure = sum(b["cost"] for b in held.values())
        cost_per = price + kalshi_fee_per(price, 20)
        peak = max(peak, equity)
        brake = 0.5 if BRAKE and equity < peak * (1 - BRAKE) else 1.0
        frac = min(KELLY * brake * (win_p - cost_per) / (1 - cost_per), MAX_BET_FRAC)
        stake = min(equity * frac, cash, equity * MAX_EXPOSURE_FRAC - exposure)
        count = min(int(min(stake, MAX_STAKE) // cost_per), MAX_CONTRACTS)
        if count < 1:
            continue
        cost = count * (price + kalshi_fee_per(price, count))
        cash -= cost
        b = {"ticker": r["ticker"], "time": datetime.fromtimestamp(r["t"], timezone.utc).isoformat()[:16],
             "side": side, "count": count, "price": round(price, 3), "cost": round(cost, 2),
             "model_p": round(win_p, 3), "edge": round(edge, 3), "close": r["close"],
             "won": (r["y"] == 1) == (side == "yes")}
        held[r["ticker"]] = b
        bets.append(b)
        bet_groups.add(r["group"])
    for b in held.values():                                    # settle the rest
        b["payout"] = b["count"] if b["won"] else 0.0
        cash += b["payout"]
    for b in bets:
        b["pnl"] = round(b["payout"] - b["cost"], 2)
    return cash, bets


def summarize(name, bankroll, cash, bets):
    pnl = cash - bankroll
    wins = sum(b["won"] for b in bets)
    top2 = sum(sorted((b["pnl"] for b in bets), reverse=True)[:2])
    lines = [f"**{name}, ${bankroll}:** final ${cash:,.2f} ({pnl / bankroll:+.1%}), "
             f"{len(bets)} bets, {wins} won"
             + (f" ({wins / len(bets):.0%})" if bets else "")
             + f", P&L without best 2 bets: ${pnl - top2:+,.2f}"]
    return "\n".join(lines)


def brier(p, y, w):
    return float(np.sum(w * (p - y) ** 2) / np.sum(w))


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    evaluate(load(a.days), "model")


def evaluate(data, name):
    rows = []
    for d in data:
        rows += rows_for(d)
    # The current month isn't over: the only markets settled so far are ones that hit
    # their level early (all YES). Keeping them would bias both training and testing.
    this_month = month_of(datetime.now(timezone.utc).timestamp())
    dropped = {r["ticker"] for r in rows if month_of(r["close"]) >= this_month}
    rows = [r for r in rows if month_of(r["close"]) < this_month]
    print(f"dropped {len(dropped)} markets from the unfinished current month")
    markets = {r["ticker"] for r in rows}
    print(f"{len(rows)} rows from {len(markets)} markets")

    months = sorted({month_of(r["close"]) for r in rows})
    test = []
    coefs = None
    for m in months:
        train = [r for r in rows if month_of(r["close"]) < m]
        if len({r["ticker"] for r in train}) < MIN_TRAIN_MARKETS:
            continue
        X, y, w = matrix(train)
        model = fit(X, y, w)
        coefs = model
        fold = [r for r in rows if month_of(r["close"]) == m]
        if not fold:
            continue
        p = predict(model, matrix(fold)[0])
        for r, q in zip(fold, p):
            r["model"] = float(q)
        test += fold
        print(f"  month {m // 12}-{m % 12 + 1:02d}: trained on {len({r['ticker'] for r in train})} "
              f"markets, testing {len({r['ticker'] for r in fold})}")

    if not test:
        print("not enough history to test -- need more months of data")
        return
    for r in test:
        r["poly_p"] = r["poly"]
    X, y, w = matrix(test)
    out = [f"# Model backtest: {len({r['ticker'] for r in test})} test markets, "
           f"{len({r['group'] for r in test})} independent groups "
           f"(walk-forward, never trained on what it bets)\n",
           "## Accuracy (Brier score, lower is better)",
           f"- Model: {brier(np.array([r['model'] for r in test]), y, w):.4f}",
           f"- Kalshi price: {brier(np.array([r['mid'] for r in test]), y, w):.4f}",
           f"- Polymarket price: {brier(np.array([r['poly'] for r in test]), y, w):.4f}\n",
           "## Betting (quarter-Kelly, max 10% per market, hold to settlement)"]
    all_bets = {}
    for key, name in (("model", "Model"), ("poly_p", "Trust Polymarket price")):
        for bank in (100, 200):
            cash, bets = simulate(test, key, bank)
            out.append(summarize(name, bank, cash, bets))
            all_bets[(key, bank)] = bets
    bm = all_bets[("model", 200)]
    by_month = defaultdict(float)
    for b in bm:
        by_month[datetime.fromtimestamp(b["close"], timezone.utc).strftime("%Y-%m")] += b["pnl"]
    out.append("\n## Model P&L by month ($200)")
    out += [f"- {k}: ${v:+,.2f}" for k, v in sorted(by_month.items())]
    out.append("\n## What the model learned (weights, last training run)")
    b, _, _ = coefs
    for f, c in sorted(zip(FEATURES, b[1:]), key=lambda x: -abs(x[1])):
        out.append(f"- {f}: {c:+.3f}")
    text = "\n".join(out)
    open(f"{name}_report.md", "w", encoding="utf-8").write(text)
    with open(f"{name}_bets.csv", "w", newline="", encoding="utf-8") as fh:
        if bm:
            wr = csv.DictWriter(fh, fieldnames=list(bm[0]))
            wr.writeheader()
            wr.writerows(bm)
    print("\n" + text)


if __name__ == "__main__":
    main()
