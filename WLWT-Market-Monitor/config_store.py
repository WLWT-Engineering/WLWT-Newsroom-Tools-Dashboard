"""
Tiny shared config store (config.json). Both market_monitor.py and wlwt_site.py
read their section at startup; the Settings page writes it back.

Design: passive load/save + section helpers. `ensure_section` seeds a section
from code defaults on first run (so config.json is created automatically and the
app never breaks if the file is missing). Writes are atomic.
"""

import os
import json
import threading

CONFIG_PATH = "config.json"
_LOCK = threading.Lock()
_cache = None


def load():
    global _cache
    with _LOCK:
        if _cache is None:
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    _cache = json.load(f)
                if not isinstance(_cache, dict):
                    _cache = {}
            except Exception:  # noqa: BLE001  (missing/corrupt -> start empty)
                _cache = {}
        return dict(_cache)


def save(cfg):
    global _cache
    with _LOCK:
        _cache = dict(cfg)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cache, f, indent=2)
        os.replace(tmp, CONFIG_PATH)


def get_section(name):
    return load().get(name, {})


def set_section(name, data):
    cfg = load()
    cfg[name] = data
    save(cfg)


def ensure_section(name, default):
    """Return the stored section; if absent, seed it from `default` and persist."""
    cfg = load()
    if name not in cfg:
        cfg[name] = default
        save(cfg)
        return default
    return cfg[name]
