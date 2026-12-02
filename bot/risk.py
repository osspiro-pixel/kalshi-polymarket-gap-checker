"""
Risk layer. The brain proposes, this disposes.
Entry gates + exit rules (stop loss, take profit, trailing stop, time stop,
brain flip).
"""

import time

from . import config as C
from .decision_engine import hold_value


def exposure(state):
    return sum(p.count * p.entry for p in state.positions.values())


def allow_entry(state, d):
    """Return (ok, reason, count) -- count may be cut down to fit limits."""
    state.roll_day()
    km = state.k[d.ticker]
    now = time.time()
    if C.KILL_FILE.exists():
        return False, "kill switch file present", 0
    if -state.realized_today >= C.MAX_DAILY_LOSS_USD:
        return False, "daily loss limit hit", 0
    if now - km.quote.ts > 10:
        return False, "quote stale (>10s)", 0
    if km.close_ts and km.close_ts - now < C.EXIT_BEFORE_CLOSE_MIN * 60 * 2:
        return False, "too close to market close", 0
    if now - state.last_entry.get(d.ticker, 0) < C.DECISION_COOLDOWN_SEC:
        return False, "cooldown", 0
    state.order_times = [t for t in state.order_times if now - t < 60]
    if len(state.order_times) >= C.MAX_ORDERS_PER_MIN:
        return False, "order rate limit", 0

    held = state.positions.get(d.ticker)
    side = "yes" if d.action == "BUY_YES" else "no"
    if held and held.side != side:
        return False, "holding the other side", 0
    if held:
        bid = km.quote.yes_bid if held.side == "yes" else km.quote.no_bid
        if bid < held.entry:
            return False, "no averaging down into a losing position", 0
    in_market = held.count * held.entry if held else 0
    room = min(C.MAX_PER_MARKET_USD - in_market,
               C.MAX_TOTAL_EXPOSURE_USD - exposure(state),
               C.MAX_PER_TRADE_USD)
    count = min(d.count, int(room // d.price)) if d.price else 0
    if count < 1:
        return False, "no room under exposure limits", 0
    return True, "ok", count


def exit_reason(state, pos):
    km = state.k.get(pos.ticker)
    if not km or not km.quote.yes_bid and not km.quote.yes_ask:
        return None, 0
    bid = km.quote.yes_bid if pos.side == "yes" else km.quote.no_bid
    if not bid:
        return None, 0
    pos.high = max(pos.high, bid)
    now = time.time()
    if bid <= pos.entry - C.STOP_LOSS:
        return f"STOP LOSS bid {bid:.3f} <= {pos.entry - C.STOP_LOSS:.3f}", bid
    if bid >= pos.entry + C.TAKE_PROFIT:
        return f"TAKE PROFIT bid {bid:.3f}", bid
    if pos.high > pos.entry and pos.high - bid >= C.TRAILING_STOP:
        return f"TRAILING STOP high {pos.high:.3f} -> {bid:.3f}", bid
    v = hold_value(state, pos.ticker, pos.side)
    if km.close_ts and km.close_ts - now < C.EXIT_BEFORE_CLOSE_MIN * 60:
        # Binary contracts pay $1 or $0 at close. Selling early only makes sense
        # if the bid is worth more than our estimate; otherwise hold to settlement.
        if v < 0:
            return f"TIME STOP near close, bid {bid:.3f} > fair", bid
        return None, bid
    if v < C.EXIT_IF_EDGE_BELOW:
        return f"BRAIN FLIP bid {bid:.3f} is {-v:.3f} above fair value", bid
    return None, bid
