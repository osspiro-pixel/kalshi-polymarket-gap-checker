"""
Kalshi REST + WebSocket with RSA-PSS request signing.
One persistent aiohttp session = reused TCP/TLS connections = lower latency.
"""

import base64
import json
import time
import uuid
from urllib.parse import urlparse

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from . import config as C


def load_key(path):
    with open(path, "rb") as fh:
        return serialization.load_pem_private_key(fh.read(), password=None)


def sign(private_key, ts_ms: str, method: str, path: str) -> str:
    """Kalshi signs: timestamp_ms + METHOD + path (no query string)."""
    msg = (ts_ms + method.upper() + path.split("?")[0]).encode()
    sig = private_key.sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return base64.b64encode(sig).decode()


class Kalshi:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session
        self.key = load_key(C.KALSHI_PRIVATE_KEY_PATH) if C.KALSHI_PRIVATE_KEY_PATH else None
        self.base_path = urlparse(C.KALSHI_REST).path          # /trade-api/v2

    # ---------------------------------------------------------------- auth
    def headers(self, method, path):
        if not self.key:
            return {}
        ts = str(int(time.time() * 1000))
        return {
            "KALSHI-ACCESS-KEY": C.KALSHI_KEY_ID,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": sign(self.key, ts, method, path),
        }

    async def req(self, method, endpoint, params=None, body=None, auth=False):
        path = self.base_path + endpoint
        h = {"Content-Type": "application/json"}
        if auth:
            h.update(self.headers(method, path))
        async with self.s.request(method, C.KALSHI_REST + endpoint, params=params,
                                  data=json.dumps(body) if body else None,
                                  headers=h) as r:
            txt = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"Kalshi {method} {endpoint} {r.status}: {txt[:300]}")
            return json.loads(txt) if txt else {}

    # ---------------------------------------------------------------- market data
    async def series(self, category):
        out, cursor = [], None
        while True:
            p = {"limit": 200}
            if cursor:
                p["cursor"] = cursor
            r = await self.req("GET", "/series", p)
            batch = r.get("series", [])
            out += [s for s in batch if s.get("category") == category]
            cursor = r.get("cursor")
            if not cursor or not batch:
                return out

    async def markets(self, series_ticker):
        r = await self.req("GET", "/markets",
                           {"series_ticker": series_ticker, "status": "open", "limit": 200})
        return r.get("markets", [])

    # ---------------------------------------------------------------- account
    async def balance(self):
        r = await self.req("GET", "/portfolio/balance", auth=True)
        if "balance_dollars" in r:
            return float(r["balance_dollars"])
        return float(r.get("balance", 0)) / 100

    async def positions(self):
        r = await self.req("GET", "/portfolio/positions",
                           {"limit": 200, "count_filter": "position"}, auth=True)
        return r.get("market_positions", [])

    async def order(self, ticker, side, action, count, price, reduce_only=False):
        """Limit order. side='yes'|'no', action='buy'|'sell', price in dollars
        for THAT side. IOC by default so nothing is left resting."""
        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "side": side,
            "action": action,
            "type": "limit",
            "count": int(count),
            f"{side}_price_dollars": f"{price:.4f}",
            "time_in_force": C.TIME_IN_FORCE,
        }
        if reduce_only:
            body["reduce_only"] = True
        if action == "buy":
            # hard cap in cents: price + 2c/contract headroom for fees
            body["buy_max_cost"] = int(round(count * (price + 0.02) * 100)) + 1
        r = await self.req("POST", "/portfolio/orders", body=body, auth=True)
        return r.get("order", r)

    # ---------------------------------------------------------------- websocket
    async def ws(self):
        path = urlparse(C.KALSHI_WS).path                       # /trade-api/ws/v2
        return await self.s.ws_connect(C.KALSHI_WS, headers=self.headers("GET", path),
                                       heartbeat=10, max_msg_size=0)
