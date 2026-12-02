"""
BRANCH 2 - suspicious whales.
Big Polymarket trades scored on: FRESH wallet, LONGSHOT buy, FOCUSED wallet.
Score >= 2 becomes a signal pushing the matched Kalshi market the same way.
"""

import asyncio
import time

from .. import config as C
from ..state import Signal, fnum


def direction(trade):
    """+1 if the trade bets on YES, -1 if on NO."""
    out = (trade.get("outcome") or "").lower()
    idx = trade.get("outcomeIndex")
    is_yes = out == "yes" or (out not in ("yes", "no") and idx in (0, "0"))
    buy = (trade.get("side") or "").upper() == "BUY"
    return 1 if is_yes == buy else -1


def make(state, session):
    cache = {}
    sem = asyncio.Semaphore(4)

    async def profile(wallet):
        if wallet in cache and time.time() - cache[wallet][1] < 3600:
            return cache[wallet][0]
        async with sem:
            async with session.get(f"{C.POLY_DATA}/activity",
                                   params={"user": wallet, "limit": 200}) as r:
                acts = await r.json(content_type=None)
        if isinstance(acts, dict):
            acts = acts.get("data") or []
        trades = [a for a in acts or [] if a.get("type") == "TRADE"]
        prof = {"n": len(trades), "markets": len({a.get("conditionId") for a in trades}),
                "capped": len(acts or []) >= 200}
        cache[wallet] = (prof, time.time())
        return prof

    async def handle(t):
        w = t.get("proxyWallet")
        tk = state.poly_to_k.get(t.get("conditionId"))
        if not w or not tk:
            return
        try:
            prof = await profile(w)
        except Exception:
            return
        sig = score_trade(t, prof, tk)
        if sig:
            state.add_signal(sig)
    return handle


def score_trade(t, prof, ticker, ts=None):
    """Shared by the live bot and the simulator, so both use identical rules.
    prof = {"n": past trades, "markets": distinct markets, "capped": bool}."""
    price = fnum(t.get("price"))
    score, why = 0, []
    if not prof["capped"] and prof["n"] <= 10:
        score += 1; why.append("fresh")
    if (t.get("side") or "").upper() == "BUY" and price < C.LONGSHOT:
        score += 1; why.append("longshot")
    if not prof["capped"] and prof["markets"] <= 2:
        score += 1; why.append("focused")
    if score < 2:
        return None
    usd = fnum(t.get("size")) * price
    size_term = min(usd / 20000, 1)                    # $20k+ = full size credit
    strength = min(1.0, score / 3 * (0.5 + 0.5 * size_term))
    kw = {"ts": ts} if ts else {}
    return Signal("whale", ticker, direction(t) * C.W_WHALE * strength, strength,
                  note=f"{'/'.join(why)} ${usd:,.0f} {(t.get('proxyWallet') or '')[:8]}", **kw)
