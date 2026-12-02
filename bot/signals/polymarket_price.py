"""
BRANCH 1 - cross-venue price.
Polymarket has ~10x Kalshi's volume on many crypto questions, so its price is
an independent estimate of the true probability. If Kalshi is cheaper, that
points to YES on Kalshi (and vice versa). This is a directional bet that Kalshi
converges toward Polymarket -- not a locked arb, since we don't hedge on Poly.
"""

import math

from ..state import Signal


def make(state):
    def on_price(pm):
        tk = state.poly_to_k.get(pm.cid)
        km = state.k.get(tk) if tk else None
        if not km or not km.quote.mid or not pm.quote.mid:
            return
        if abs(pm.quote.mid - 0.5) < 1e-9 and pm.quote.volume < 1000:
            return                      # untraded new market sitting at its 0.50 default
        shift = pm.quote.mid - km.quote.mid
        # more Poly volume + tighter Poly spread = trust it more
        spread = max(pm.quote.yes_ask - pm.quote.yes_bid, 0.001)
        vol_term = min(math.log10(max(pm.quote.volume, 10)) / 6, 1)     # $1M -> 1.0
        strength = max(0.0, min(1.0, vol_term * (1 - min(spread / 0.10, 1))))
        sigs = [s for s in state.signals.get(tk, []) if s.source != "poly_price"]
        state.signals[tk] = sigs
        state.add_signal(Signal("poly_price", tk, shift, strength,
                                note=f"poly {pm.quote.mid:.3f} vs kalshi {km.quote.mid:.3f}"))
    return on_price
