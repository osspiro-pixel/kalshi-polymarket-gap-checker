"""
BRANCH 3 - proven wallets.
Wallets from longshot_wallets.csv (longshot_wallet_scan.py) whose record is very
unlikely to be luck. When one trades a matched market, follow it.
Reloads the file every 10 minutes so you can rerun the hunter any time.
"""

import csv
import math
import time

from .. import config as C
from ..state import Signal, fnum
from .large_trades import direction


def make(state):
    wallets, loaded = {}, [0.0]

    def reload():
        if time.time() - loaded[0] < 600:
            return
        loaded[0] = time.time()
        wallets.clear()
        try:
            with open(C.SMART_WALLET_FILE, encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    luck = fnum(row.get("chance_by_luck")) or 1.0
                    if luck <= C.SMART_WALLET_MAX_LUCK:
                        # luck 1e-2 -> 0.33, 1e-6 -> 1.0
                        wallets[row["wallet"].lower()] = min(1.0, -math.log10(luck) / 6)
        except FileNotFoundError:
            pass

    async def handle(t):
        reload()
        w = (t.get("proxyWallet") or "").lower()
        tk = state.poly_to_k.get(t.get("conditionId"))
        if w not in wallets or not tk:
            return
        strength = wallets[w]
        usd = fnum(t.get("size")) * fnum(t.get("price"))
        state.add_signal(Signal("smart_wallet", tk,
                                direction(t) * C.W_SMART_WALLET * strength, strength,
                                note=f"proven wallet {w[:8]} ${usd:,.0f}"))
    return handle
