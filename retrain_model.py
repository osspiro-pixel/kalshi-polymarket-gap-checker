"""
retrain_model.py -- fit the daily model on ALL cached history and save its weights
for the live bot (bot/live_trader.py). Re-run weekly (weekly_retrain.bat does it).

  python retrain_model.py
"""
import json
import sys
import time
import types

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules["requests"] = types.ModuleType("requests")

import market_simulator as sim
import model
import daily_backtest as daily

sim.get = lambda *a, **k: None          # cache only
model.STEP_H, model.END_BUFFER, model.MAX_QUOTE_AGE = 5 / 60, 120, 600

# Live model = AVERAGE of two models (chosen on Dec-May, tested on Jun-Nov in better.py):
#   "old": market prices only     "new": adds the real coin price + volatility
# Their log-odds are averaged in bot/live_trader.py.
data = daily.build(365)
rows = [r for d in data for r in model.rows_for(d)]
MIN_MARKETS = 200
n_markets = len({r["ticker"] for r in rows})
if n_markets < MIN_MARKETS:
    # Nov 23: no internet -> 0 rows -> model.fit crashed (IndexError). Keep the old model instead.
    sys.exit(f"only {n_markets} markets of training data (need {MIN_MARKETS}; offline?) - "
             f"kept the existing bot/model_weights.json")
ALL = list(model.FEATURES)
out = {"trained_at": time.strftime("%Y-%m-%d %H:%M"), "markets": len({r["ticker"] for r in rows}),
       "combine": "average", "models": []}
for name, feats in (("old", list(model.OLD_FEATURES)), ("new", ALL)):
    model.FEATURES = feats
    b, mu, sd = model.fit(*model.matrix(rows))
    out["models"].append({"name": name, "features": feats,
                          "coef": [float(x) for x in b[1:]], "scale": [float(x) for x in sd]})
    print(f"{name} model:")
    for f, c in sorted(zip(feats, b[1:]), key=lambda x: -abs(x[1]))[:6]:
        print(f"  {f:>14}: {c:+.3f}")
model.FEATURES = ALL
json.dump(out, open("bot/model_weights.json", "w"), indent=1)
print(f"saved bot/model_weights.json (average of 2 models, {out['markets']} markets)")
