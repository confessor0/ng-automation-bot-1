"""Where the scanner keeps its cache (Railway volume when mounted)."""
import json
import os
import re

_persistent = os.environ.get("TRADING_DB_DIR") or ("/data" if os.path.isdir("/data") else None)
CACHE_DIR = os.environ.get("SCANNER_CACHE_DIR") or (
    os.path.join(_persistent, "scanner") if _persistent else "scanner_cache")


def path(*parts):
    full = os.path.join(CACHE_DIR, *parts)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    return full


def safe_name(symbol):
    return re.sub(r"[^A-Za-z0-9]+", "_", symbol)


def read_json(name, default):
    try:
        with open(path(name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(name, value):
    target = path(name)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(tmp, target)
