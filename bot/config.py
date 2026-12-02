"""
All the knobs in one place. Secrets come from a .env file next to this one
(copy .env.example to .env). Never put keys in this file.
"""

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_env():
    f = HERE / ".env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

# ---------------------------------------------------------------- keys / mode
KALSHI_KEY_ID = os.getenv("KALSHI_KEY_ID", "")
KALSHI_PRIVATE_KEY_PATH = os.getenv("KALSHI_PRIVATE_KEY_PATH", "")
# LIVE=1 in .env places real orders. Anything else = dry run (logs only).
LIVE = os.getenv("LIVE", "0") == "1"
DEMO = os.getenv("KALSHI_DEMO", "0") == "1"   # Kalshi's fake-money exchange

KALSHI_REST = ("https://demo-api.kalshi.co/trade-api/v2" if DEMO
               else "https://api.elections.kalshi.com/trade-api/v2")
KALSHI_WS = ("wss://demo-api.kalshi.co/trade-api/ws/v2" if DEMO
             else "wss://api.elections.kalshi.com/trade-api/ws/v2")
POLY_GAMMA = "https://gamma-api.polymarket.com/markets"
POLY_EVENTS = "https://gamma-api.polymarket.com/events"
POLY_DATA = "https://data-api.polymarket.com"

# ---------------------------------------------------------------- universe
CATEGORY = "Crypto"
KEYWORDS = ["bitcoin", "btc", "ethereum", "eth", "solana", "xrp", "crypto"]
MIN_VOLUME = 100
MATCH_SCORE = 0.40              # Jaccard threshold for Kalshi<->Poly pairs
UNIVERSE_REFRESH_SEC = 600      # rebuild market list + matches every 10 min

# ---------------------------------------------------------------- feeds
POLY_PRICE_POLL_SEC = 3         # Polymarket prices (no public WS used here)
POLY_TRADES_POLL_SEC = 2        # whale tape
WHALE_MIN_USD = 2000

# ---------------------------------------------------------------- branches
# Each branch nudges the brain's fair probability. Weights are KNOBS:
# set them from wallet_backtest.py results, not vibes.
W_POLY_PRICE = 0.5              # how much to trust Polymarket's price vs Kalshi's
W_WHALE = 0.04                  # max prob shift from one suspicious whale trade
W_SMART_WALLET = 0.08           # max prob shift from a luck-test-passed wallet
SMART_WALLET_FILE = HERE.parent / "longshot_wallets.csv"
SMART_WALLET_MAX_LUCK = 0.01
SIGNAL_HALF_LIFE_SEC = 900      # whale/wallet signals fade by half every 15 min
LONGSHOT = 0.15
LONGSHOT_SHRINK = 0.15          # favorite-longshot fix: cheap prices are ~15% too high

# ---------------------------------------------------------------- decisions
MIN_EDGE = 0.03                 # need 3c of edge per contract AFTER fees
MIN_CONFIDENCE = 0.5            # 0-1, from how many/which branches agree
KELLY_FRACTION = 0.25           # quarter-Kelly sizing
DECISION_COOLDOWN_SEC = 30      # don't re-enter the same market within this

# ---------------------------------------------------------------- risk
BANKROLL_USD = 200              # what the bot is allowed to think it has
MAX_PER_TRADE_USD = 20
MAX_PER_MARKET_USD = 40
MAX_TOTAL_EXPOSURE_USD = 150
MAX_DAILY_LOSS_USD = 40         # realized loss today -> stop opening trades
MAX_ORDERS_PER_MIN = 10

STOP_LOSS = 0.10                # exit if bid drops 10c below entry
TAKE_PROFIT = 0.20              # exit if bid rises 20c above entry
TRAILING_STOP = 0.08            # once up, exit if it gives back 8c from the high
EXIT_BEFORE_CLOSE_MIN = 30      # near close: sell only if bid > fair, else hold to $1/$0 payout
EXIT_IF_EDGE_BELOW = -0.03      # bid is 3c+ ABOVE brain's fair value -> take the money

TIME_IN_FORCE = "immediate_or_cancel"   # fast, no resting orders left behind
KILL_FILE = HERE / "STOP"       # create a file named STOP here to halt new entries

LOG_DIR = HERE / "logs"

# ---------------------------------------------------------------- daily strategy (bot/live_trader.py)
# Values chosen by the walk-forward backtest (protect.py / power.py). Re-check after retraining.
DAILY_MIN_EDGE = 0.04           # edge per contract after Kalshi's fee (chosen on Dec-May, better.py)
DAILY_MAX_PRICE = 0.85          # never pay more than 85c (chosen on Dec-May, better.py)
DAILY_BRAKE = 0.20              # half-size bets while the bankroll is 20%+ below its peak
DAILY_KELLY = 0.25              # quarter-Kelly
DAILY_MAX_BET_FRAC = 0.10       # max 10% of the bankroll on one market
DAILY_MAX_EXPOSURE = 0.75       # keep at least 25% in cash
DAILY_NO_BET_LAST_MIN = 15      # no new bets in the last 15 min: Kalshi prices the 60-second
                                # settlement average there and the model doesn't (Nov 18 logs)
