"""
Connect your Kalshi account to the bot.

Run:  python -m bot.connect_kalshi   (or double-click connect_kalshi.bat)

It asks for your Kalshi API key, saves it to bot/.env (never uploaded to
GitHub), then logs in and shows your balance so you know it worked.
It always leaves LIVE=0 (dry run). Flip LIVE=1 in bot/.env yourself
only when you're ready for real orders.
"""

import asyncio
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"


def ask(prompt, default=""):
    v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip().strip('"')
    return v or default


def main():
    print("\n=== Connect Kalshi account ===")
    print("1) Log in at kalshi.com, open your account settings, find 'API Keys', create a new key.")
    print("2) Copy the Key ID and download the private key (.pem) file.\n")

    key_id = ask("Paste your Key ID")
    pem = ask("Path to the .pem file (drag the file into this window)")
    pem = pem.replace("\\", "/")
    if not key_id or not Path(pem).is_file():
        sys.exit("Missing Key ID or .pem file not found. Nothing saved.")
    demo = ask("Use Kalshi DEMO (fake money)? y/n", "n").lower().startswith("y")

    ENV.write_text(
        "# Written by connect_kalshi.py. Never share or upload this file.\n"
        f"KALSHI_KEY_ID={key_id}\n"
        f"KALSHI_PRIVATE_KEY_PATH={pem}\n"
        f"KALSHI_DEMO={1 if demo else 0}\n"
        "LIVE=0\n",
        encoding="utf-8",
    )
    print(f"\nSaved to {ENV}")

    # load the new settings and test the login
    for k in ("KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH", "KALSHI_DEMO", "LIVE"):
        os.environ.pop(k, None)
    import aiohttp
    from . import config  # noqa: F401  (reads the new .env)
    from .kalshi_client import Kalshi

    async def check():
        async with aiohttp.ClientSession() as s:
            return await Kalshi(s).balance()

    try:
        bal = asyncio.run(check())
    except Exception as e:
        sys.exit(f"Saved, but login failed: {e}\nCheck the Key ID matches the .pem file.")
    print(f"Connected. {'DEMO' if demo else 'Kalshi'} balance: ${bal:,.2f}")
    print("Bot is still in dry run (LIVE=0). Set LIVE=1 in bot/.env for real orders.")


if __name__ == "__main__":
    main()
