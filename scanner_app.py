"""Web pages and breakout scanner only. The trading bot never starts and orders are refused.

Run with `python scanner_app.py` instead of `python bot.py`.
"""
import os

os.environ["ORDERS_DISABLED"] = "true"  # before anything reads it; broker.place_order enforces it

import threading
import time

CHECK_SECONDS = 900
FIRST_RETRY_SECONDS = 1800
MAX_RETRY_SECONDS = 6 * 3600


def keep_signed_in(token_manager, sleep=time.sleep):
    """Renew the Fyers login before it expires. Back off on failure so the account is not locked."""
    retry = FIRST_RETRY_SECONDS
    while True:
        wait = CHECK_SECONDS
        try:
            if not token_manager.is_token_valid() or token_manager.is_token_expiring_soon(hours=2):
                if not token_manager.ensure_valid_token():
                    wait, retry = retry, min(retry * 2, MAX_RETRY_SECONDS)
                else:
                    retry = FIRST_RETRY_SECONDS
        except Exception as exc:
            print(f"Fyers login check failed: {exc}")
            wait, retry = retry, min(retry * 2, MAX_RETRY_SECONDS)
        sleep(wait)


if __name__ == "__main__":
    from src.token_manager import TokenManager
    from src.web_server import run_web_server
    print("Scanner-only mode: no trading loop, all orders are refused.")
    threading.Thread(target=keep_signed_in, args=(TokenManager.get_instance(),), daemon=True).start()
    run_web_server()
