"""
THE BRAIN. Every branch's signals for a market come in; one decision comes out:
BUY_YES, BUY_NO or PASS -- with price, size, edge and the reasons.

  1. Start from Kalshi's own mid price.
  2. Move it by Polymarket's price (branch 1), whale trades (branch 2) and
     proven wallets (branch 3). Old whale/wallet signals fade out.
  3. Correct for favorite-longshot bias (cheap contracts are overpriced).
  4. Edge = fair probability - (ask + Kalshi taker fee), for each side.
  5. Size with quarter-Kelly, then the risk layer caps it.
"""

import math
import time
from dataclasses import dataclass, field

from . import config as C


def kalshi_fee_per(price, count):
    total = 0.07 * count * price * (1 - price)
    return math.ceil(total * 100 - 1e-9) / 100 / max(count, 1)


@dataclass
class Decision:
    ticker: str
    action: str                  # BUY_YES / BUY_NO / PASS
    fair: float = 0.0
    price: float = 0.0
    count: int = 0
    edge: float = 0.0
    confidence: float = 0.0
    edge_yes: float = 0.0
    edge_no: float = 0.0
    reasons: list = field(default_factory=list)


def fair_prob(state, ticker):
    km = state.k[ticker]
    p = km.quote.mid
    if not p:
        return None, 0.0, []
    sigs = state.signals.get(ticker, [])
    live = []
    flow_shift, misses = 0.0, 1.0
    for s in sigs:
        w = s.weight_now(C.SIGNAL_HALF_LIFE_SEC) if s.source != "poly_price" else s.strength
        if w < 0.02:
            continue
        live.append(s)
        if s.source == "poly_price":
            p += C.W_POLY_PRICE * s.strength * s.prob_shift
        else:
            # whale/wallet shifts already include their weight; apply the fade
            flow_shift += s.prob_shift * (w / max(s.strength, 1e-9))
        misses *= (1 - w)
    p += max(-0.15, min(0.15, flow_shift))
    state.signals[ticker] = live                     # drop dead signals

    # favorite-longshot correction
    if p < C.LONGSHOT:
        p *= (1 - C.LONGSHOT_SHRINK)
    elif p > 1 - C.LONGSHOT:
        p = 1 - (1 - p) * (1 - C.LONGSHOT_SHRINK)
    confidence = 1 - misses                          # 0 = no signals, ->1 = many strong
    return max(0.01, min(0.99, p)), confidence, live


def kelly_count(q, cost):
    """q = prob this side wins, cost = price + fee per contract."""
    if cost >= 1 or q <= cost:
        return 0
    f = (q - cost) / (1 - cost) * C.KELLY_FRACTION
    stake = min(C.BANKROLL_USD * f, C.MAX_PER_TRADE_USD)
    return int(stake // cost)


def evaluate(state, ticker) -> Decision:
    km = state.k.get(ticker)
    if not km or not km.quote.yes_ask or not km.quote.yes_bid:
        return Decision(ticker, "PASS", reasons=["no quote"])
    p, conf, live = fair_prob(state, ticker)
    if p is None:
        return Decision(ticker, "PASS", reasons=["no mid"])

    q = km.quote
    # fee depends on count; estimate with a 20-contract order, recompute after sizing
    yes_cost = q.yes_ask + kalshi_fee_per(q.yes_ask, 20)
    no_cost = q.no_ask + kalshi_fee_per(q.no_ask, 20)
    edge_yes, edge_no = p - yes_cost, (1 - p) - no_cost

    reasons = [f"{s.source}:{s.prob_shift:+.3f}@{s.strength:.2f} {s.note}" for s in live]
    d = Decision(ticker, "PASS", fair=round(p, 4), confidence=round(conf, 3),
                 edge_yes=round(edge_yes, 4), edge_no=round(edge_no, 4), reasons=reasons)

    side, edge, price, win_p = (("yes", edge_yes, q.yes_ask, p) if edge_yes >= edge_no
                                else ("no", edge_no, q.no_ask, 1 - p))
    if edge < C.MIN_EDGE:
        d.reasons.append(f"edge {edge:+.3f} < {C.MIN_EDGE}")
        return d
    if conf < C.MIN_CONFIDENCE:
        d.reasons.append(f"confidence {conf:.2f} < {C.MIN_CONFIDENCE}")
        return d

    count = kelly_count(win_p, price + kalshi_fee_per(price, 20))
    if count < 1:
        d.reasons.append("kelly size < 1 contract")
        return d
    real_edge = win_p - (price + kalshi_fee_per(price, count))   # exact fee for this size
    if real_edge < C.MIN_EDGE:
        d.reasons.append(f"edge after exact fee {real_edge:+.3f} too small")
        return d

    d.action = "BUY_YES" if side == "yes" else "BUY_NO"
    d.price, d.count, d.edge = price, count, round(real_edge, 4)
    return d


def hold_value(state, ticker, side):
    """For a side we already hold: brain's win probability minus what we'd get
    selling right now (the bid). Negative = the market pays more than we think
    it's worth -> sell. Uses the bid, not the ask, so a wide spread alone never
    triggers an exit right after entry."""
    km = state.k.get(ticker)
    p, _, _ = fair_prob(state, ticker)
    if p is None or not km:
        return 0.0
    bid = km.quote.yes_bid if side == "yes" else km.quote.no_bid
    q = p if side == "yes" else 1 - p
    return q - bid if bid else 0.0
