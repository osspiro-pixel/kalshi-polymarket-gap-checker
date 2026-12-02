"""
Shared in-memory state. Everything reads/writes here; no disk on the hot path.
"""

import math
import time
from dataclasses import dataclass, field


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class Quote:
    yes_bid: float = 0.0
    yes_ask: float = 0.0
    volume: float = 0.0
    ts: float = 0.0

    @property
    def no_bid(self):
        return round(1 - self.yes_ask, 4) if self.yes_ask else 0.0

    @property
    def no_ask(self):
        return round(1 - self.yes_bid, 4) if self.yes_bid else 0.0

    @property
    def mid(self):
        return (self.yes_bid + self.yes_ask) / 2 if self.yes_bid and self.yes_ask else 0.0


@dataclass
class KMarket:
    ticker: str
    title: str
    close_ts: float
    quote: Quote = field(default_factory=Quote)
    poly_slug: str = ""          # matched Polymarket market, if any
    poly_cid: str = ""


@dataclass
class PMarket:
    slug: str
    cid: str
    title: str
    quote: Quote = field(default_factory=Quote)


@dataclass
class Signal:
    """One branch's opinion. prob_shift > 0 means 'YES more likely than priced'."""
    source: str
    ticker: str
    prob_shift: float
    strength: float              # 0-1, how sure this branch is
    ts: float = field(default_factory=lambda: time.time())
    note: str = ""

    def weight_now(self, half_life):
        return self.strength * math.pow(0.5, (time.time() - self.ts) / half_life)


@dataclass
class Position:
    ticker: str
    side: str                    # yes / no
    count: int
    entry: float                 # avg price paid per contract (that side)
    high: float = 0.0            # best bid seen since entry (for trailing stop)
    opened: float = field(default_factory=lambda: time.time())


class State:
    def __init__(self):
        self.k: dict[str, KMarket] = {}
        self.p: dict[str, PMarket] = {}            # by conditionId
        self.poly_to_k: dict[str, str] = {}        # poly cid -> kalshi ticker
        self.signals: dict[str, list[Signal]] = {}
        self.positions: dict[str, Position] = {}
        self.last_entry: dict[str, float] = {}
        self.realized_today = 0.0
        self.day = time.strftime("%Y-%m-%d")
        self.order_times: list[float] = []
        self.dirty: set[str] = set()               # tickers needing re-evaluation

    def add_signal(self, s: Signal):
        self.signals.setdefault(s.ticker, []).append(s)
        self.dirty.add(s.ticker)

    def roll_day(self):
        d = time.strftime("%Y-%m-%d")
        if d != self.day:
            self.day, self.realized_today = d, 0.0
