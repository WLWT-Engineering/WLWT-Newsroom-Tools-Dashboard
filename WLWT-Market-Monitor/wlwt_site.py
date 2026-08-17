"""
WLWT Newsroom Tools — one site, one server, one port (dark theme).

  /                 Home (two big doors)
  /monitor          Channel 5 Market Monitor  (existing dashboard, unchanged)
  /market_status.json, /snap/<f>, /focus, /history   monitor data
  /reports          Post-Show Report form  (the section landing)
  /reports/new      Post-Show Report form  (alias, used by Home button)
  /reports/trends   Review hub: recent reports -> flagged repeats -> the numbers
  /report/<id>      one report: view + update status/root cause (GET/POST)

The Market Monitor engine (capture loop + state) is imported from
market_monitor.py and runs in a background thread; this file owns the single
HTTP server. Post-Show Report data lives in reports_db.py (SQLite).

Stage 2 (not yet wired): a browser Settings page, nightly reports.db backup.
"""

import os
import json
import html
import glob
import time
import calendar
import hashlib
import secrets
import threading
from urllib.parse import urlparse, parse_qs, quote
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import market_monitor as mon
import reports_db as rdb
import maintenance_db as mnt
import config_store
from datetime import date, timedelta

PORT = 8090
WHO = "you"   # Stage 2: remember a name per browser

SHOWS_BY_SHIFT = {
    "Morning":   ["4AM", "5AM", "6AM"],
    "Afternoon": ["Noon", "4PM", "5PM"],
    "Evening":   ["6PM", "7PM", "7:30PM", "11PM"],
}
SHIFTS = list(SHOWS_BY_SHIFT.keys())
CATEGORIES = ["audio (mics/IFBs)", "audio (systems)", "video/camera", "robo pedestal (movement)",
              "graphics", "teleprompter", "live shots", "playout/bitcentral", "weather",
              "studio mon wall", "other"]
SYSTEMS_BY_CATEGORY = {
    "audio (mics/IFBs)": ["mic 1", "mic 2", "mic 3", "mic 4", "mic 5", "mic 6", "mic 7", "mic 8",
                          "mic 9", "mic 10", "lavalier", "IFB 1", "IFB 2", "IFB 3", "IFB 4",
                          "IFB 5", "IFB 6", "(other / not listed)"],
    "audio (systems)": ["Wheatstone", "IFB receivers", "mic receivers", "sound effects board", "(other / not listed)"],
    "video/camera": ["camera 1", "camera 2", "camera 3", "camera 4", "camera 5", "camera 6",
                     "camera 7", "camera 8", "camera 9", "camera 10", "camera 11", "camera 12",
                     "lighting/coloring", "(other / not listed)"],
    "robo pedestal (movement)": ["pedestal 1", "pedestal 2", "pedestal 3", "pedestal 4", "robotic controller", "(other / not listed)"],
    "graphics": ["switcher", "HATMOS", "(other / not listed)"],
    "teleprompter": ["prompter software", "prompter monitor", "hand control", "(other / not listed)"],
    "live shots": ["TVU", "satellite shot", "microwave shot", "receiver", "(other / not listed)"],
    "playout/bitcentral": ["Bitcentral server", "clip playout", "ingest", "(other / not listed)"],
    "weather": ["weather graphics", "traffic cameras", "weather computers", "(other / not listed)"],
    "studio mon wall": ["array", "left mon wall", "weather mon wall", "(other / not listed)"],
    "other": ["(other / not listed)"],
}
POSITIONS = ["producer", "director", "audio operator", "technical director",
             "graphics", "editor", "engineer", "other"]
SEVERITIES = ["minor", "moderate", "major", "critical"]
REPEAT_THRESHOLD = 3


def load_reports_config():
    """Load the Post-Show Report lists from config.json (seeding it from the
    defaults above on first run) and apply them live to this module."""
    global SHOWS_BY_SHIFT, SHIFTS, CATEGORIES, POSITIONS, REPEAT_THRESHOLD, SYSTEMS_BY_CATEGORY
    default = {"shows_by_shift": SHOWS_BY_SHIFT, "categories": CATEGORIES,
               "positions": POSITIONS, "repeat_threshold": REPEAT_THRESHOLD,
               "systems_by_category": SYSTEMS_BY_CATEGORY}
    rc = config_store.ensure_section("reports", default)
    SHOWS_BY_SHIFT = rc.get("shows_by_shift") or SHOWS_BY_SHIFT
    SHIFTS = list(SHOWS_BY_SHIFT.keys())
    CATEGORIES = rc.get("categories") or CATEGORIES
    POSITIONS = rc.get("positions") or POSITIONS
    SYSTEMS_BY_CATEGORY = rc.get("systems_by_category") or SYSTEMS_BY_CATEGORY
    try:
        REPEAT_THRESHOLD = max(1, int(rc.get("repeat_threshold", REPEAT_THRESHOLD)))
    except Exception:  # noqa: BLE001
        pass


load_reports_config()

MAINT_AREAS = ["MCR", "Studio", "Transmitter", "Tech Core", "Building"]
MAINT_PRIORITIES = ["normal", "high", "low"]


def load_maintenance_config():
    global MAINT_AREAS
    mc = config_store.ensure_section("maintenance", {"areas": MAINT_AREAS})
    MAINT_AREAS = mc.get("areas") or MAINT_AREAS


load_maintenance_config()

BACKUP_DIR = "backups"


def load_site_config():
    """Ensure the 'site' section (settings passcode + backup prefs) exists.
    Ships with a default passcode of 1111 so Settings is locked out of the box —
    change it (or remove the passcode) in Settings once you're in."""
    return config_store.ensure_section("site", {
        "settings_pin": _hash_pin("1111"),
        "backups": {"enabled": True, "keep_days": 14},
    })


# ---- light settings guard (optional shared passcode; hashed, never plaintext) ----
def _hash_pin(pw, salt=None):
    salt = salt or os.urandom(8).hex()
    h = hashlib.pbkdf2_hmac("sha256", (pw or "").encode(), salt.encode(), 100000).hex()
    return {"hash": h, "salt": salt}


def pin_is_set():
    return bool((config_store.get_section("site").get("settings_pin") or {}).get("hash"))


def check_pin(pw):
    p = config_store.get_section("site").get("settings_pin") or {}
    if not p.get("hash"):
        return True                                    # no passcode set -> open
    return _hash_pin(pw, p.get("salt"))["hash"] == p["hash"]


def _set_pin(pw):
    site = config_store.get_section("site")
    site["settings_pin"] = _hash_pin(pw) if pw else None
    config_store.set_section("site", site)


# ---- short-lived unlock sessions (in-memory; cleared on restart) ----
SESSIONS = {}
SESSION_TTL = 1800  # 30 minutes


def new_session():
    tok = secrets.token_urlsafe(18)
    SESSIONS[tok] = time.time() + SESSION_TTL
    return tok


def valid_session(tok):
    if not tok:
        return False
    exp = SESSIONS.get(tok)
    if not exp:
        return False
    if exp < time.time():
        SESSIONS.pop(tok, None)
        return False
    return True


load_site_config()   # seed config.json's 'site' section (default passcode 1111)


# ---- backups ----
def _list_backups():
    return sorted(glob.glob(os.path.join(BACKUP_DIR, "reports-*.db")))


def prune_backups(keep_days):
    cutoff = time.time() - max(1, keep_days) * 86400
    for fp in _list_backups():
        try:
            if os.path.getmtime(fp) < cutoff:
                os.remove(fp)
        except OSError:
            pass


def do_backup():
    dst = rdb.backup(BACKUP_DIR)
    keep = (config_store.get_section("site").get("backups") or {}).get("keep_days", 14)
    prune_backups(keep)
    return dst


def backup_loop():
    """Once a day while the app runs, make a dated copy of reports.db and prune
    old ones. Robust to the PC being off overnight: it backs up the first time it
    sees a day with no backup yet."""
    while True:
        try:
            bk = config_store.get_section("site").get("backups") or {}
            if bk.get("enabled", True):
                today = time.strftime("%Y%m%d")
                if not os.path.exists(os.path.join(BACKUP_DIR, "reports-%s.db" % today)):
                    do_backup()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3600)


def _last_backup_info():
    files = _list_backups()
    if not files:
        return "none yet", 0
    return os.path.basename(files[-1]), len(files)

# --------------------------------- styling --------------------------------
NAV_CSS = """
 .wl-hdr{background:linear-gradient(100deg,#04123f,#0a3aa0);color:#fff;padding:12px 24px;display:flex;align-items:center;gap:22px}
 .wl-badge{background:#fff;color:#04123f;font-weight:800;border-radius:7px;padding:6px 10px;font-size:15px;text-decoration:none}
 .wl-nav{display:flex;gap:20px;align-items:center}
 .wl-nav a{color:#a9c2e2;text-decoration:none;font-weight:600;font-size:14px}
 .wl-nav a.on{color:#fff;text-decoration:underline}
 .brk{background:#E23B4E;color:#fff;border-radius:20px;padding:1px 8px;font-size:11px;font-weight:700;margin-left:6px}
 .wl-right{margin-left:auto;display:flex;gap:14px;align-items:center;color:#a9c2e2;font-size:13px}
 .wl-right a{color:#fff;font-weight:700;text-decoration:none}
 .wl-right a.on{text-decoration:underline}
 .bkbanner{display:none;align-items:center;gap:10px;background:#3a1220;border-bottom:1px solid #5c2130;color:#ff9aa6;padding:9px 24px;font-size:13px;font-weight:600}
 .bkbanner .go{margin-left:auto}
 .bkbanner .b{font-size:12px;font-weight:600;padding:5px 10px;border-radius:7px;background:#E23B4E;color:#fff;text-decoration:none}
"""

SITE_CSS = """
 *{box-sizing:border-box;font-family:Segoe UI,Calibri,Arial,sans-serif}
 body{margin:0;background:#0E1E33;color:#eaf1f8}
 main{padding:24px;max-width:1060px;margin:0 auto}
 a{color:#7fb0f5}
 h1{font-size:22px;margin:2px 0 4px;color:#fff}
 h2{font-size:14px;margin:20px 0 8px;color:#cfe0f2;letter-spacing:.3px}
 .sub{color:#8ba3bd;font-size:13.5px;margin-bottom:16px}
 .hint{color:#8ba3bd;font-size:12.5px;margin:0 0 10px}
 .subnav{background:#13273f;padding:9px 24px;display:flex;gap:18px;font-size:13px;border-bottom:1px solid #24445f}
 .subnav a{color:#7fb0f5;text-decoration:none;font-weight:600}.subnav a.on{color:#fff;text-decoration:underline}
 /* home doors */
 .doors{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:20px}
 .door{background:#16324F;border:1px solid #274a68;border-radius:16px;overflow:hidden;display:flex;flex-direction:column;min-height:340px}
 .door:hover{box-shadow:0 10px 26px rgba(0,0,0,.35)}
 .thumb{height:168px;display:block}
 .mon{background:#0b1a2e;display:grid;grid-template-columns:repeat(3,1fr);gap:4px;padding:4px}
 .mc{border-radius:4px}.mc.l{background:#17314c;border:2px solid #1DB954}.mc.b{background:#17314c;border:2px solid #E23B4E}.mc.o{background:#0e1c2e;border:2px solid #31465e}
 .repthumb{background:#132a44;padding:18px;display:flex;flex-direction:column;gap:10px;justify-content:center}
 .repflag{background:rgba(242,180,65,.14);color:#f2b441;border-left:4px solid #f2b441;border-radius:8px;padding:9px 12px;font-size:14px;font-weight:700}
 .chp{background:#0e2137;border:1px solid #2b4a68;border-radius:20px;padding:4px 12px;font-size:12.5px;color:#a9c2e2;display:inline-block}
 .cap{padding:20px 22px 22px;display:flex;flex-direction:column;flex:1}
 .cap h3{margin:0 0 6px;font-size:22px}
 .hlink{color:#fff;text-decoration:none}
 .cap p{margin:0;color:#9fb3c8;font-size:14px}
 .stat{font-size:14px;margin:14px 0 0;color:#cfe0f2}
 .grn{color:#39d07f;font-weight:700}.red{color:#ff6b7a;font-weight:700}.amb{color:#f2b441;font-weight:700}
 .acts{margin-top:auto;display:flex;gap:10px;flex-wrap:wrap;padding-top:16px}
 .btn{padding:12px 20px;border-radius:9px;font-size:14.5px;font-weight:600;text-decoration:none;display:inline-block;border:1px solid transparent;cursor:pointer}
 .pri{background:#2F80ED;color:#fff}.gho{background:transparent;color:#cfe0f2;border:1px solid #3a5a7a}
 .foot{color:#5f7690;font-size:12px;margin-top:20px;text-align:center}
 /* flags */
 .flagsum{background:rgba(242,180,65,.14);color:#f2b441;border-radius:8px;padding:8px 12px;font-weight:700;font-size:13.5px;margin-bottom:10px}
 .flagcard{display:flex;align-items:center;gap:14px;background:#16324F;border:1px solid #274a68;border-radius:10px;padding:12px 14px;margin-bottom:10px;text-decoration:none;color:inherit}
 .flagcard.air{border-left:4px solid #E23B4E}
 .count{font-size:28px;font-weight:800;color:#fff;min-width:52px;text-align:center}.count span{font-size:14px;color:#8ba3bd}
 .fbody{flex:1}.ftitle{font-weight:700;font-size:14px;color:#fff}.fmeta{color:#8ba3bd;font-size:12.5px;margin-top:2px}.fmeta .air{color:#ff6b7a;font-weight:600}
 .fbar{height:6px;background:#0b1a2e;border-radius:3px;margin-top:7px;overflow:hidden}.fbar span{display:block;height:100%;background:#2F80ED}
 .flagcard.air .fbar span{background:#E23B4E}
 .chev{color:#5f7690;font-size:22px;font-weight:700}
 /* numbers */
 .cards{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:6px 0 4px}
 @media(max-width:640px){.cards{grid-template-columns:1fr 1fr}}
 .mcard{background:#16324F;border:1px solid #274a68;border-radius:10px;padding:11px 13px}
 .mcard .l{font-size:11.5px;color:#8ba3bd}.mcard .v{font-size:22px;font-weight:800;margin-top:2px;color:#fff}.mcard .v.r{color:#ff6b7a}
 .grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
 @media(max-width:640px){.grid2{grid-template-columns:1fr}}
 .panel{background:#16324F;border:1px solid #274a68;border-radius:10px;padding:14px 16px}
 .panel h3{margin:0 0 12px;font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:#8ba3bd}
 .weeks{display:flex;align-items:flex-end;gap:10px;height:110px}
 .wk{flex:1;display:flex;flex-direction:column;align-items:center;gap:5px;height:100%;justify-content:flex-end}
 .wk .bar{width:70%;background:#2F80ED;border-radius:4px 4px 0 0;position:relative;min-height:2px}
 .wk .bar .air{position:absolute;bottom:0;left:0;right:0;background:#E23B4E;border-radius:4px 4px 0 0}
 .wk .lab{font-size:10.5px;color:#7c93ab}
 .hbar{display:flex;align-items:center;gap:8px;margin:7px 0;font-size:12.5px}
 .hbar .nm{width:130px;flex:none;color:#dfe9f4;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .hbar .track{flex:1;height:14px;background:#0b1a2e;border-radius:7px;overflow:hidden}
 .hbar .fill{height:100%;background:#2F80ED}
 .hbar .n{width:24px;text-align:right;color:#8ba3bd}
 .shift{display:flex;gap:10px}.sc{flex:1;background:#0e2137;border:1px solid #274a68;border-radius:8px;padding:10px;text-align:center}
 .sc .n{font-size:20px;font-weight:800;color:#fff}.sc .l{font-size:11.5px;color:#8ba3bd;margin-top:2px}
 /* tables + cards */
 .card{background:#16324F;border:1px solid #274a68;border-radius:10px;padding:14px 16px;margin-bottom:14px}
 .tscroll{overflow-x:auto}
 table{width:100%;border-collapse:collapse;font-size:12px;min-width:680px}
 th{text-align:left;color:#8ba3bd;font-weight:600;padding:8px;border-bottom:1px solid #274a68;white-space:nowrap}
 td{padding:8px;border-bottom:1px solid #1d3a54;white-space:nowrap;color:#dfe9f4}
 .pill{display:inline-block;padding:2px 9px;border-radius:20px;font-size:11.5px;font-weight:600;background:#22415f;color:#cfe0f2;text-decoration:none}
 .pill.ok{background:rgba(57,208,127,.16);color:#39d07f}
 .s-open{background:rgba(242,180,65,.16);color:#f2b441}.s-investigating{background:rgba(47,128,237,.2);color:#7fb0f5}.s-resolved{background:rgba(57,208,127,.16);color:#39d07f}
 .sh{font-weight:600;color:#cfe0f2}
 .back{color:#7fb0f5;font-size:12.5px;font-weight:600;text-decoration:none}
 .head{display:flex;align-items:center;gap:12px;margin:8px 0 2px;flex-wrap:wrap}
 .head .nm{font-size:24px;font-weight:800;color:#fff}
 .head .cat{color:#8ba3bd;font-size:13px}
 .repeat{background:rgba(226,59,78,.16);color:#ff6b7a;border:1px solid rgba(226,59,78,.4);border-radius:20px;padding:3px 10px;font-size:11.5px;font-weight:700}
 .sbar{width:60%;background:#E23B4E;border-radius:4px 4px 0 0;min-height:3px}
 td.desc{color:#9fb3c8;white-space:normal;max-width:280px}
 td .air,.air{color:#ff6b7a;font-weight:600}
 /* maintenance */
 .grp{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:#8ba3bd;margin:16px 0 8px}
 .grp.od{color:#ff6b7a}
 .task{display:flex;align-items:flex-start;gap:12px;background:#16324F;border:1px solid #274a68;border-radius:10px;padding:11px 14px;margin-bottom:8px}
 .task.od{border-left:3px solid #E23B4E}
 .cbx{width:22px;height:22px;border:2px solid #3a5a7a;border-radius:5px;flex:none;margin-top:1px;cursor:pointer;background:#0e2137;padding:0}
 .cbx:hover{border-color:#39d07f}
 .tbody{flex:1}.tname{font-weight:600;font-size:14px;color:#fff}
 .tmeta{color:#8ba3bd;font-size:12px;margin-top:3px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
 .rbadge{border-radius:20px;padding:1px 8px;font-size:10.5px;font-weight:700}
 .b-daily{background:rgba(47,128,237,.2);color:#7fb0f5}.b-weekly{background:rgba(155,120,240,.2);color:#c3aef5}.b-monthly{background:rgba(242,180,65,.18);color:#f2b441}
 .area{background:#0e2137;border:1px solid #2b4a68;border-radius:20px;padding:1px 8px;font-size:10.5px;color:#a9c2e2}
 .od .due{color:#ff6b7a;font-weight:600}
 .grp.done{color:#39d07f}
 .task.done{background:#122a20;border-color:#1f4633}
 .task.done .tname{color:#9fc7b4;text-decoration:line-through}
 .cbx.on{background:#39d07f;border-color:#39d07f;position:relative}
 .cbx.on::after{content:"\2713";color:#08231a;font-weight:800;font-size:15px;position:absolute;top:-3px;left:3px}
 .donemeta{color:#6fae8f}
 .prog{display:flex;align-items:center;gap:10px;margin:12px 0 4px}
 .pbar{flex:1;height:8px;background:#0e2137;border:1px solid #22415f;border-radius:6px;overflow:hidden;max-width:280px}
 .pbar span{display:block;height:100%;background:#39d07f}
 .ptext{font-size:12px;color:#8ba3bd}
 .undoform{margin-left:auto;align-self:center}
 .undo{background:none;border:0;color:#7fb0f5;font-size:12px;font-weight:600;cursor:pointer;padding:0}
 .undo:hover{text-decoration:underline}
 .calhead{display:flex;align-items:center;gap:14px;margin-bottom:10px}.calhead h1{margin:0}
 .cnav{display:flex;gap:6px;margin-left:auto}.cnav a{width:32px;height:30px;border:1px solid #2b4a68;border-radius:7px;display:flex;align-items:center;justify-content:center;color:#a9c2e2;text-decoration:none;font-weight:600}
 .cnav a.wide{width:auto;padding:0 12px}
 .cgrid{display:grid;grid-template-columns:repeat(7,1fr);gap:5px}
 .dow{text-align:center;color:#8ba3bd;font-size:11px;font-weight:600;padding:4px 0}
 .cell{background:#12283f;border:1px solid #22415f;border-radius:8px;min-height:76px;padding:5px 6px;font-size:11px}
 .cell.pad{background:transparent;border:0}
 .cell.today{border-color:#2F80ED;background:#16324F}
 .dnum{color:#cfe0f2;font-weight:700;font-size:11.5px}.cell.today .dnum{color:#7fb0f5}
 .cchip{display:block;border-radius:4px;padding:1px 5px;margin-top:3px;font-size:9.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .cc-week{background:rgba(155,120,240,.22);color:#c3aef5}.cc-month{background:rgba(242,180,65,.2);color:#f2b441}.cc-daily{color:#7c93ab}.cc-od{background:rgba(226,59,78,.22);color:#ff9aa6}
 .seg{display:flex;gap:8px;margin-top:4px}
 .seg button{flex:1;padding:10px;border-radius:8px;border:2px solid #274a68;background:#132a44;color:#9fb3c8;font-weight:700;cursor:pointer;font-size:13.5px}
 .seg button.on{border-color:#2F80ED;background:#12365c;color:#fff}
 .subopt{background:#12283f;border:1px dashed #2b4a68;border-radius:9px;padding:12px 14px;margin-top:10px}
 .dows{display:flex;gap:6px;flex-wrap:wrap}
 .dowchip input{display:none}
 .dowchip span{display:inline-block;width:40px;text-align:center;padding:7px 0;border-radius:7px;border:1px solid #2b4a68;background:#0e2137;color:#9fb3c8;font-size:12px;font-weight:600;cursor:pointer}
 .dowchip input:checked+span{background:#2F80ED;border-color:#2F80ED;color:#fff}
 a.syslink{color:#7fb0f5;text-decoration:none}a.syslink:hover{text-decoration:underline}
 .note{background:rgba(242,180,65,.1);border:1px solid rgba(242,180,65,.3);color:#f2b441;border-radius:8px;padding:8px 12px;font-size:12px;margin-top:8px}
 .saved{background:rgba(57,208,127,.14);border:1px solid rgba(57,208,127,.4);color:#39d07f;border-radius:8px;padding:9px 12px;font-size:13px;font-weight:600;margin-bottom:12px}
 .sec{background:#16324F;border:1px solid #274a68;border-radius:10px;padding:15px 16px;margin-bottom:14px}
 .sec h2{font-size:12.5px;letter-spacing:.5px;text-transform:uppercase;color:#8ba3bd;margin:0 0 10px}
 .stepper input{width:70px;text-align:center}
 .pcbox{margin-top:16px}
 .pcbox>summary{color:#8ba3bd;font-size:12.5px;cursor:pointer;list-style:none;display:inline-block;padding:4px 0}
 .pcbox>summary::-webkit-details-marker{display:none}
 .pcbox>summary:hover{color:#cfe0f2;text-decoration:underline}
 /* forms */
 label{display:block;font-weight:600;margin:12px 0 4px;font-size:13.5px;color:#cfe0f2}
 input[type=text],input[type=date],select,textarea{width:100%;padding:9px 10px;border:1px solid #2b4a68;border-radius:7px;font-size:13.5px;background:#0e2137;color:#eaf1f8}
 .row{display:flex;gap:16px;flex-wrap:wrap}.row>div{flex:1 1 170px}
 .shift-pick{display:flex;gap:12px;margin-top:6px}
 .shift-pick button{flex:1;padding:12px 8px;border-radius:9px;border:2px solid #274a68;background:#132a44;cursor:pointer;color:#9fb3c8;font-weight:700}
 .shift-pick button.on{border-color:#2F80ED;background:#12365c;color:#fff}
 .shift-pick .u{font-size:11px;font-weight:400;display:block;margin-top:3px}
 .big{display:flex;gap:12px;margin-top:6px}
 .big button{flex:1;padding:13px;border-radius:9px;border:2px solid #274a68;background:#132a44;font-weight:700;font-size:14px;cursor:pointer;color:#9fb3c8}
 .big button.clean.on{border-color:#39d07f;background:rgba(57,208,127,.14);color:#39d07f}
 .big button.issues.on{border-color:#f2b441;background:rgba(242,180,65,.14);color:#f2b441}
 .issuebox{margin-top:14px;border:1px dashed #7a5f2a;border-radius:9px;padding:14px;background:#152436}
 .issuehead{font-weight:700;color:#f2b441;font-size:13.5px;margin-bottom:6px}
 .addlink{color:#7fb0f5;font-weight:600;font-size:13px;margin-top:10px;display:inline-block;cursor:pointer}
 .submit{margin-top:16px;background:#2F80ED;color:#fff;border:0;padding:11px 20px;border-radius:8px;font-weight:600;font-size:14px;cursor:pointer}
"""

NAV_SCRIPT = """
<script>
(function(){
 function upd(){
  var x=new XMLHttpRequest(); x.open('GET','/market_status.json?_='+Date.now(),true); x.timeout=6000;
  x.onreadystatechange=function(){ if(x.readyState===4 && x.status===200){ try{
    var d=JSON.parse(x.responseText), st=d.stations||{}, brk=[];
    for(var k in st){ if(st.hasOwnProperty(k) && st[k].state==='BREAKING') brk.push(k); }
    var b=document.getElementById('mm-brk-badge');
    if(b){ if(brk.length){ b.style.display=''; b.textContent='\\u25cf '+brk.length; } else { b.style.display='none'; } }
    var ban=document.getElementById('mm-brk-banner'), t=document.getElementById('mm-brk-text');
    if(ban){ if(brk.length){ ban.style.display='flex'; if(t) t.textContent=brk.join(', ')+' live off-schedule \\u2014 possible breaking'; } else { ban.style.display='none'; } }
  }catch(e){} } };
  try{ x.send(); }catch(e){}
 }
 upd(); setInterval(upd,20000);
})();
</script>
"""


def esc(s):
    return html.escape("" if s is None else str(s))


def nav_html(active):
    def cls(name):
        return ' class="on"' if name == active else ""
    return (
        '<div class="wl-hdr">'
        '<a class="wl-badge" href="/">WLWT 5</a>'
        '<nav class="wl-nav">'
        '<a href="/"' + cls("home") + '>Home</a>'
        '<a href="/monitor"' + cls("monitor") + '>Market Monitor '
        '<span id="mm-brk-badge" class="brk" style="display:none"></span></a>'
        '<a href="/reports"' + cls("reports") + '>Post-Show Report</a>'
        '<a href="/maintenance"' + cls("maintenance") + '>Maintenance</a>'
        '</nav>'
        '<span class="wl-right"><a href="/settings"' + cls("settings") + '>\u2699 Settings</a>'
        '<span>' + esc(WHO) + '</span></span>'
        '</div>'
        '<div id="mm-brk-banner" class="bkbanner">\u26a0 <span id="mm-brk-text"></span>'
        '<span class="go"><a class="b" href="/monitor">Open monitor \u2192</a></span></div>'
    )


def page(title, active, body):
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>" + esc(title) + "</title>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<style>" + NAV_CSS + SITE_CSS + "</style></head><body>"
        + nav_html(active) + body + NAV_SCRIPT + "</body></html>"
    )


# --------------------------------- pages -----------------------------------
def mon_counts():
    live = brk = off = unk = 0
    with mon.LOCK:
        for s in mon.STATE["stations"].values():
            st = s.get("state")
            if st == "BREAKING":
                brk += 1
            elif st == "LIVE":
                live += 1
            elif st == "OFF":
                off += 1
            else:
                unk += 1
    return live, brk, off, unk


def home_body():
    live, brk, off, unk = mon_counts()
    c = rdb.counts()
    fl = rdb.flags(REPEAT_THRESHOLD)
    # maintenance summary
    today = date.today()
    m_over = m_today = m_week = 0
    for _t, _st in mnt.all_status(today):
        if _st["state"] == "overdue":
            m_over += 1
        elif _st["state"] == "today":
            m_today += 1
        elif _st["effective_due"] and (_st["effective_due"] - today).days <= 7:
            m_week += 1
    maint_counts = {"over": m_over, "today": m_today, "week": m_week}
    maint_line = ("%d overdue \u00b7 %d due today" % (m_over, m_today)) if (m_over or m_today) else "nothing due right now"
    maint_stat = (('<span class="red">%d overdue</span> \u00b7 ' % m_over) if m_over else "") + \
                 ('%d due today \u00b7 %d this week' % (m_today, m_week))
    mon_stat = ('<span class="grn">%d live</span> \u00b7 <span class="red">%d breaking</span> \u00b7 %d off'
                % (live, brk, off))
    rep_stat = ('<span class="amb">%d flagged repeat%s</span> \u00b7 %d open \u00b7 %d clean shifts (30d)'
                % (len(fl), "" if len(fl) == 1 else "s", c["open"], c["clean_shifts"]))
    flag_line = ('%d recurring issue%s to look at' % (len(fl), "" if len(fl) == 1 else "s")) if fl else "no recurring issues right now"
    return (
        '<main>'
        '<h1>WLWT Newsroom Tools</h1>'
        '<div class="sub">' + esc(time.strftime("%A, %b %d")) + '</div>'
        '<div class="doors">'
        # ---- Market Monitor ----
        '<div class="door">'
        '<a class="thumb mon" href="/monitor"><div class="mc l"></div><div class="mc l"></div><div class="mc b"></div>'
        '<div class="mc o"></div><div class="mc l"></div><div class="mc l"></div></a>'
        '<div class="cap"><h3><a class="hlink" href="/monitor">Channel 5 Market Monitor</a></h3>'
        '<p>Live look at the market \u2014 who\u2019s on air, who\u2019s breaking.</p>'
        '<div class="stat">' + mon_stat + '</div>'
        '<div class="acts"><a class="btn pri" href="/monitor">Open monitor \u2192</a></div></div></div>'
        # ---- Post-Show Report ----
        '<div class="door">'
        '<a class="thumb repthumb" href="/reports/trends"><div class="repflag">' + esc(flag_line) + '</div>'
        '<div><span class="chp">' + str(c["open"]) + ' open</span> '
        '<span class="chp">' + str(c["investigating"]) + ' investigating</span></div></a>'
        '<div class="cap"><h3><a class="hlink" href="/reports">Post-Show Report</a></h3>'
        '<p>File a post-show report, track repeat problems, and see trends.</p>'
        '<div class="stat">' + rep_stat + '</div>'
        '<div class="acts"><a class="btn pri" href="/reports/new">Post-show report</a>'
        '<a class="btn gho" href="/reports/trends">Trends</a></div></div></div>'
        # ---- Maintenance ----
        '<div class="door">'
        '<a class="thumb repthumb" href="/maintenance"><div class="repflag">' + esc(maint_line) + '</div>'
        '<div><span class="chp">' + str(maint_counts["today"]) + ' due today</span> '
        '<span class="chp">' + str(maint_counts["week"]) + ' this week</span></div></a>'
        '<div class="cap"><h3><a class="hlink" href="/maintenance">Maintenance</a></h3>'
        '<p>Recurring engineering tasks \u2014 what\u2019s due, on a calendar.</p>'
        '<div class="stat">' + maint_stat + '</div>'
        '<div class="acts"><a class="btn pri" href="/maintenance/new">Add task</a>'
        '<a class="btn gho" href="/maintenance/calendar">Calendar</a></div></div></div>'
        '</div>'
        '<div class="foot">WLWT internal tools \u00b7 newsroom server \u00b7 anyone on the LAN can open them</div>'
        '</main>'
    )


def reports_subnav(active):
    def cls(n):
        return ' class="on"' if n == active else ""
    return ('<div class="subnav">'
            '<a href="/reports"' + cls("new") + '>Post-Show Report</a>'
            '<a href="/reports/trends"' + cls("trends") + '>Trends</a></div>')


def _options(values, selected=None):
    return "".join('<option%s>%s</option>' % (' selected' if v == selected else '', esc(v)) for v in values)


def new_report_body():
    today = time.strftime("%Y-%m-%d")
    shift_btns = "".join(
        '<button type="button" class="shiftbtn%s" data-shift="%s" onclick="pickShift(this)">%s<span class="u">%s</span></button>'
        % (" on" if s == "Morning" else "", esc(s), esc(s), esc(" \u00b7 ".join(SHOWS_BY_SHIFT[s])))
        for s in SHIFTS)
    body = (
        reports_subnav("new") +
        '<main><h1>Post-show report</h1>'
        '<p class="hint">One quick report per shift block. Clean reports set the baseline that repeat-flags are measured against.</p>'
        '<form method="POST" action="/reports/new" class="card" id="repform">'
        '<div class="row">'
        '<div><label>Your name</label><input type="text" name="reporter" required></div>'
        '<div><label>Date</label><input type="date" name="date" value="' + today + '"></div>'
        '<div><label>Position</label><select name="position">' + _options(POSITIONS) + '</select></div>'
        '</div>'
        '<label>Shift</label>'
        '<input type="hidden" name="shift" id="shiftval" value="Morning">'
        '<div class="shift-pick">' + shift_btns + '</div>'
        '<label>How did it go?</label>'
        '<input type="hidden" name="outcome" id="outcomeval" value="clean">'
        '<div class="big">'
        '<button type="button" class="clean on" id="btnclean" onclick="pickOutcome(\'clean\')">\u2713 Ran clean</button>'
        '<button type="button" class="issues" id="btnissues" onclick="pickOutcome(\'issues\')">\u25b2 Had issues</button>'
        '</div>'
        '<div id="issues" style="display:none"></div>'
        '<button type="submit" class="submit">Submit report</button>'
        '</form></main>'
        '<script>var SHOWS=' + json.dumps(SHOWS_BY_SHIFT) + ';var CATS=' + json.dumps(CATEGORIES) + ';var SEV=' + json.dumps(SEVERITIES) + ';var SYS=' + json.dumps(SYSTEMS_BY_CATEGORY) + ';var n=0;'
        'function opts(a,s){var o="";for(var i=0;i<a.length;i++){o+="<option"+(a[i]===s?" selected":"")+">"+a[i]+"</option>";}return o;}'
        'function curShift(){return document.getElementById("shiftval").value;}'
        'function issueHTML(){n++;var shows=SHOWS[curShift()]||[];'
        'return \'<div class="issuebox"><div class="issuehead">Issue \'+n+\'</div>\'+'
        '\'<div class="row"><div><label>Which show</label><select name="issue_show" class="showsel">\'+opts(shows)+\'</select></div>\'+'
        '\'<div><label>Category</label><select name="issue_category" class="catsel" onchange="fillSys(this)"><option value="">Choose one\u2026</option>\'+opts(CATS)+\'</select></div>\'+'
        '\'<div><label>System</label><select name="issue_system" class="syssel" onchange="toggleOther(this)"><option value="">Choose a category first\u2026</option></select>\'+'
        '\'<input type="text" name="issue_system_other" class="sysother" placeholder="name the equipment" style="display:none;margin-top:6px"></div></div>\'+'
        '\'<div class="row"><div><label>Severity</label><select name="issue_severity">\'+opts(SEV,"moderate")+\'</select></div>\'+'
        '\'<div><label>Reached air?</label><select name="issue_reached"><option>yes</option><option>no</option></select></div></div>\'+'
        '\'<label>What happened</label><textarea name="issue_desc" rows="2"></textarea></div>\';}'
        'function fillSys(c){var b=c.closest(".issuebox");var s=b.querySelector(".syssel");var a=(SYS[c.value]||[]).slice();'
        'if(a.indexOf("(other / not listed)")<0)a.push("(other / not listed)");'
        'var h=\'<option value="">Choose one\u2026</option>\';for(var i=0;i<a.length;i++){h+=\'<option>\'+a[i]+\'</option>\';}s.innerHTML=h;toggleOther(s);}'
        'function toggleOther(s){var b=s.closest(".issuebox");var o=b.querySelector(".sysother");o.style.display=(s.value==="(other / not listed)")?"":"none";if(o.style.display==="none")o.value="";}'
        'function pickShift(b){document.getElementById("shiftval").value=b.getAttribute("data-shift");'
        'var bs=document.getElementsByClassName("shiftbtn");for(var i=0;i<bs.length;i++)bs[i].className="shiftbtn"+(bs[i]===b?" on":"");'
        'var shows=SHOWS[curShift()]||[];var sels=document.getElementsByClassName("showsel");'
        'for(var j=0;j<sels.length;j++){sels[j].innerHTML=opts(shows);}}'
        'function pickOutcome(o){document.getElementById("outcomeval").value=o;'
        'document.getElementById("btnclean").className="clean"+(o==="clean"?" on":"");'
        'document.getElementById("btnissues").className="issues"+(o==="issues"?" on":"");'
        'var box=document.getElementById("issues");'
        'if(o==="issues"){box.style.display="";if(!box.innerHTML){box.innerHTML=issueHTML()+\'<span class="addlink" onclick="addIssue()">+ Add another issue</span>\';}}'
        'else{box.style.display="none";}}'
        'function addIssue(){var box=document.getElementById("issues");var link=box.querySelector(".addlink");'
        'var d=document.createElement("div");d.innerHTML=issueHTML();box.insertBefore(d.firstChild,link);}'
        '</script>'
    )
    return body


def _recent_table(items):
    out = ['<div class="card"><div class="tscroll"><table>'
           '<tr><th>Date</th><th>Shift</th><th>Show</th><th>Position</th><th>Category</th>'
           '<th>Severity</th><th>System</th><th>Status</th><th>Reporter</th></tr>']
    if not items:
        out.append('<tr><td colspan="9" style="color:#8ba3bd">No reports yet. File the first post-show report.</td></tr>')
    for it in items:
        if it["kind"] == "clean":
            out.append('<tr><td>%s</td><td class="sh">%s</td><td>\u2014</td><td>%s</td>'
                       '<td colspan="3"><span class="pill ok">ran clean \u2014 no issues</span></td>'
                       '<td></td><td>%s</td></tr>'
                       % (esc(it["date"]), esc(it["shift"]), esc(it["position"]), esc(it["reporter"])))
        else:
            scls = {"open": "s-open", "investigating": "s-investigating", "resolved": "s-resolved"}.get(it["status"], "s-open")
            slabel = it["status"] + (" \u203a" if it["status"] != "resolved" else "")
            out.append('<tr><td>%s</td><td class="sh">%s</td><td>%s</td><td>%s</td><td>%s</td>'
                       '<td><span class="pill">%s</span></td><td><a class="syslink" href="%s">%s</a></td>'
                       '<td><a class="pill %s" href="/report/%d">%s</a></td><td>%s</td></tr>'
                       % (esc(it["date"]), esc(it["shift"]), esc(it["show"]), esc(it["position"]),
                          esc(it["category"]), esc(it["severity"]),
                          sys_url(it["category"], it["system"]), esc(it["system"]),
                          scls, it["id"], esc(slabel), esc(it["reporter"])))
    out.append('</table></div></div>')
    return "".join(out)


def _flags_block(fl):
    if not fl:
        return ('<p class="hint">Nothing recurring yet \u2014 flags appear once an issue repeats '
                '3+ times in 30 days.</p>')
    out = ['<div class="flagsum">%d recurring issue%s to look at</div>'
           % (len(fl), "" if len(fl) == 1 else "s")]
    for f in fl:
        air = ('<span class="air">%d of %d reached air</span>' % (f["air"] or 0, f["n"])) if (f["air"] or 0) else "none reached air"
        out.append(
            '<a class="flagcard %s" href="%s">'
            '<div class="count">%d<span>\u00d7</span></div>'
            '<div class="fbody"><div class="ftitle">%s \u00b7 %s</div>'
            '<div class="fmeta">last seen %s \u00b7 %s</div>'
            '<div class="fbar"><span style="width:%d%%"></span></div></div>'
            '<div class="chev">\u203a</div></a>'
            % ("air" if (f["air"] or 0) else "", sys_url(f["category"], f["system"]),
               f["n"], esc(f["category"]), esc(f["system"]),
               esc(f["last_seen"]), air, f["fill"]))
    return "".join(out)


def _numbers_block():
    t = rdb.trends(30)
    total, air = t["total"], t["air"]
    air_rate = round(100.0 * air / total) if total else 0
    fl = rdb.flags(REPEAT_THRESHOLD)
    med = rdb.median_fix_days(30)
    weeks = rdb.per_week(5)
    wmax = max([w["n"] for w in weeks], default=1) or 1
    catmax = max([r["n"] for r in t["by_cat"]], default=1) or 1
    sysmax = max([r["n"] for r in t["by_sys"]], default=1) or 1
    by_shift = {r["shift"]: r["n"] for r in t["by_shift"]}

    cards = ('<div class="cards">'
             '<div class="mcard"><div class="l">Issues logged</div><div class="v">%d</div></div>'
             '<div class="mcard"><div class="l">Reached air</div><div class="v r">%d%%</div></div>'
             '<div class="mcard"><div class="l">Repeat problems</div><div class="v">%d</div></div>'
             '<div class="mcard"><div class="l">Median fix time</div><div class="v">%s</div></div>'
             '</div>' % (total, air_rate, len(fl), ("%.1fd" % med) if med is not None else "\u2014"))

    weekbars = ""
    for w in weeks:
        bh = round(100.0 * w["n"] / wmax) if wmax else 0
        ah = round(100.0 * (w["air"] or 0) / w["n"]) if w["n"] else 0
        weekbars += ('<div class="wk"><div class="bar" style="height:%d%%">'
                     '<div class="air" style="height:%d%%"></div></div><div class="lab">%s</div></div>'
                     % (bh, ah, esc(w["label"])))

    offenders = ""
    for r in (t["by_sys"] or []):
        red = ';background:#E23B4E' if r["n"] >= 3 else ''
        offenders += ('<div class="hbar"><span class="nm"><a class="syslink" href="%s">%s \u00b7 %s</a></span>'
                      '<span class="track"><span class="fill" style="width:%d%%%s"></span></span>'
                      '<span class="n">%d</span></div>'
                      % (sys_url(r["category"], r["system"]), esc(r["category"]), esc(r["system"]),
                         round(100.0 * r["n"] / sysmax), red, r["n"]))
    if not offenders:
        offenders = '<p class="hint">No issues logged yet.</p>'

    cats = ""
    for r in (t["by_cat"] or []):
        cats += ('<div class="hbar"><span class="nm">%s</span>'
                 '<span class="track"><span class="fill" style="width:%d%%"></span></span>'
                 '<span class="n">%d</span></div>'
                 % (esc(r["category"]), round(100.0 * r["n"] / catmax), r["n"]))
    if not cats:
        cats = '<p class="hint">No issues logged yet.</p>'

    shift_cards = ""
    for s in SHIFTS:
        shift_cards += '<div class="sc"><div class="n">%d</div><div class="l">%s</div></div>' % (by_shift.get(s, 0), esc(s))

    charts = ('<div class="grid2">'
              '<div class="panel"><h3>Issues per week</h3><div class="weeks">' + weekbars + '</div></div>'
              '<div class="panel"><h3>Top offenders</h3>' + offenders + '</div>'
              '<div class="panel"><h3>By shift</h3><div class="shift">' + shift_cards + '</div></div>'
              '<div class="panel"><h3>By category</h3>' + cats + '</div>'
              '</div>')
    return cards + charts


def trends_body():
    items = rdb.recent(40)
    fl = rdb.flags(REPEAT_THRESHOLD)
    c = rdb.counts()
    return (
        reports_subnav("trends") +
        '<main><h1>Trends</h1>'
        '<p class="hint">Overview of every recent report, the recurring problems behind them, and the numbers \u2014 last 30 days.</p>'
        '<h2>Recent reports</h2>'
        '<p class="hint">%d open \u00b7 %d investigating \u00b7 %d clean shifts (30d). Click a status to update.</p>'
        % (c["open"], c["investigating"], c["clean_shifts"])
        + _recent_table(items)
        + '<h2>Flagged repeat problems</h2>'
        '<p class="hint">The same category + system logged 3 or more times in the last 30 days.</p>'
        + _flags_block(fl)
        + '<h2>The numbers</h2>'
        + _numbers_block()
        + '</main>'
    )


def sys_url(category, system):
    return "/reports/system?category=%s&system=%s" % (quote(category or ""), quote(system or ""))


def _weeks_for(rows, weeks=5):
    now = int(time.time()) + 1
    out = []
    for i in range(weeks - 1, -1, -1):
        end = now - i * 7 * 86400
        start = end - 7 * 86400
        n = sum(1 for r in rows if start <= r["created_at"] < end)
        out.append({"label": time.strftime("%b %d", time.localtime(start)), "n": n})
    return out


def system_view_body(category, system):
    rows = rdb.reports_for_system(category, system)
    head = ('<main><a class="back" href="/reports/trends">\u2039 Back to Trends</a>'
            '<div class="head"><span class="nm">' + esc(system or "(unnamed)") + '</span>'
            '<span class="cat">' + esc(category) + '</span>')
    if not rows:
        return (reports_subnav("trends") + head + '</div>'
                '<p class="hint" style="margin-top:12px">No reports logged for this system.</p></main>')

    total = len(rows)
    air = sum(1 for r in rows if r["reached_air"])
    openc = sum(1 for r in rows if r["status"] == "open")
    last_seen = rows[0]["date"]
    since = int(time.time()) - 30 * 86400
    recent_ct = sum(1 for r in rows if r["created_at"] >= since)
    flagged = recent_ct >= REPEAT_THRESHOLD
    weeks = _weeks_for(rows)
    wmax = max([w["n"] for w in weeks], default=1) or 1

    if flagged:
        head += '<span class="repeat">\u26a0 flagged repeat</span>'
    head += '</div>'

    cards = ('<div class="cards">'
             '<div class="mcard"><div class="l">Reports</div><div class="v">%d</div></div>'
             '<div class="mcard"><div class="l">Reached air</div><div class="v r">%d of %d</div></div>'
             '<div class="mcard"><div class="l">Still open</div><div class="v">%d</div></div>'
             '<div class="mcard"><div class="l">Last seen</div><div class="v" style="font-size:16px">%s</div></div>'
             '</div>' % (total, air, total, openc, esc(last_seen)))

    bars = ""
    for w in weeks:
        h = round(100.0 * w["n"] / wmax) if wmax else 0
        bars += ('<div class="wk"><div class="sbar" style="height:%d%%"></div><div class="lab">%s</div></div>'
                 % (h, esc(w["label"])))
    strip = '<div class="panel"><h3>When it acted up (per week)</h3><div class="weeks">' + bars + '</div></div>'

    trows = ['<div class="card"><div class="tscroll"><table>'
             '<tr><th>Date</th><th>Shift</th><th>Show</th><th>Severity</th><th>Air</th>'
             '<th>Status</th><th>Reporter</th><th>What happened</th></tr>']
    for r in rows:
        scls = {"open": "s-open", "investigating": "s-investigating", "resolved": "s-resolved"}.get(r["status"], "s-open")
        airtd = '<span class="air">yes</span>' if r["reached_air"] else "no"
        trows.append('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
                     '<td><a class="pill %s" href="/report/%d">%s</a></td><td>%s</td>'
                     '<td class="desc">%s</td></tr>'
                     % (esc(r["date"]), esc(r["shift"]), esc(r["show"]), esc(r["severity"]), airtd,
                        scls, r["id"], esc(r["status"]), esc(r["reporter"]), esc(r["description"])))
    trows.append('</table></div></div>')

    return (reports_subnav("trends") + head + cards + strip +
            '<h3 style="font-size:14px;color:#cfe0f2;margin:6px 0 8px">Every report for this system</h3>'
            + "".join(trows) +
            '<div class="hint" style="margin-top:10px">Read-only \u2014 this re-slices the reports you\u2019ve logged, by system.</div></main>')


def report_detail_body(r):
    scls = {"open": "s-open", "investigating": "s-investigating", "resolved": "s-resolved"}.get(r["status"], "s-open")
    air = "yes" if r["reached_air"] else "no"
    return (
        reports_subnav("trends") +
        '<main><a href="/reports/trends">\u2039 Back to Trends</a>'
        '<h1>' + esc(r["category"]) + ' \u00b7 ' + esc(r["system"]) + '</h1>'
        '<p class="sub">' + esc(r["date"]) + ' \u00b7 ' + esc(r["shift"]) + ' \u00b7 ' + esc(r["show"]) +
        ' \u00b7 reported by ' + esc(r["reporter"]) + ' \u00b7 <span class="pill ' + scls + '">' + esc(r["status"]) + '</span></p>'
        '<div class="card"><div class="row">'
        '<div><b>Severity</b><br>' + esc(r["severity"]) + '</div>'
        '<div><b>Reached air</b><br>' + air + '</div>'
        '<div><b>Position</b><br>' + esc(r["position"]) + '</div></div>'
        '<label>What happened</label><div>' + esc(r["description"]) + '</div></div>'
        '<form method="POST" action="/report/' + str(r["id"]) + '" class="card">'
        '<h2>Update</h2>'
        '<label>Status</label><select name="status">'
        + _options(["open", "investigating", "resolved"], r["status"]) + '</select>'
        '<label>Root cause / resolution</label>'
        '<textarea name="root_cause" rows="3">' + esc(r["root_cause"]) + '</textarea>'
        '<br><button type="submit" class="submit">Save</button>'
        '<span class="hint" style="margin-left:10px">Set back to \u201copen\u201d to reopen a resolved issue.</span>'
        '</form></main>'
    )


def settings_lock_body(error=""):
    banner = ('<div class="note" style="color:#ff6b7a;border-color:rgba(226,59,78,.4);background:rgba(226,59,78,.12)">'
              + esc(error) + '</div>') if error else ""
    return (
        '<main style="max-width:440px"><h1>Settings</h1>'
        '<div class="sec"><h2>\U0001f512 Settings are locked</h2>'
        + banner +
        '<form method="POST" action="/settings/unlock">'
        '<label>Passcode</label>'
        '<input type="password" name="passcode" autocomplete="off" autofocus>'
        '<br><button type="submit" class="submit">Unlock</button>'
        '</form></div>'
        '<p class="hint">Enter the newsroom settings passcode to view or change settings.</p></main>'
    )


def _station_row(s):
    on = s.get("use_schedule", bool(s.get("times")))
    return ('<tr>'
            '<td><input type="text" name="st_name" value="%s"></td>'
            '<td><input type="text" name="st_url" value="%s"></td>'
            '<td><input type="text" name="st_group" value="%s"></td>'
            '<td><select name="st_sched"><option%s>on</option><option%s>off</option></select></td>'
            '</tr>'
            % (esc(s.get("name", "")), esc(s.get("url", "")), esc(s.get("group", "")),
               " selected" if on else "", "" if on else " selected"))


def settings_body(saved="", error=""):
    m = config_store.get_section("monitor") or mon.current_monitor_config()
    r = config_store.get_section("reports") or {
        "shows_by_shift": SHOWS_BY_SHIFT, "categories": CATEGORIES,
        "positions": POSITIONS, "repeat_threshold": REPEAT_THRESHOLD}
    bk = config_store.get_section("site").get("backups") or {"enabled": True, "keep_days": 14}
    stations = m.get("stations", [])
    names = [s.get("name", "") for s in stations if s.get("name")]
    rows = "".join(_station_row(s) for s in stations) + _station_row({}) + _station_row({})
    pinned_opts = "".join('<option%s>%s</option>' % (' selected' if nm == m.get("pinned_station") else '', esc(nm))
                          for nm in [""] + names)
    recips = ", ".join(m.get("alert_recipients", []))
    rollup_checked = " checked" if m.get("daily_rollup", True) else ""
    bkup_checked = " checked" if bk.get("enabled", True) else ""
    last_name, last_n = _last_backup_info()
    shift_fields = ""
    for block, shows in (r.get("shows_by_shift") or {}).items():
        shift_fields += ('<div><label>%s</label><input type="text" name="shift_%s" value="%s"></div>'
                         % (esc(block), esc(block), esc(", ".join(shows))))
    sysmap = r.get("systems_by_category") or {}
    sys_fields = ""
    for cat in (r.get("categories") or []):
        sys_fields += ('<div style="flex:1 1 260px"><label>%s</label><input type="text" name="sys__%s" value="%s"></div>'
                       % (esc(cat), esc(cat), esc(", ".join(sysmap.get(cat, [])))))

    banner = ""
    if error:
        banner = '<div class="note" style="color:#ff6b7a;border-color:rgba(226,59,78,.4);background:rgba(226,59,78,.12)">' + esc(error) + '</div>'
    elif saved == "backup":
        banner = '<div class="saved">\u2713 Backup created in the backups/ folder.</div>'
    elif saved == "pw":
        banner = '<div class="saved">\u2713 Passcode updated.</div>'
    elif saved:
        banner = '<div class="saved">\u2713 Settings saved. List/threshold changes are live; station-list and pinned changes apply when the app restarts.</div>'

    # Passcode controls are tucked away in a collapsible at the very bottom, and
    # changing/removing requires re-entering the CURRENT passcode.
    if pin_is_set():
        passcode_box = (
            '<details class="pcbox"><summary>Change or remove passcode</summary>'
            '<form method="POST" action="/settings/passcode" class="sec" style="margin-top:10px" autocomplete="off">'
            '<label>Current passcode</label><input type="password" name="cur_passcode" autocomplete="off">'
            '<label>New passcode <span class="hint">(leave blank to keep)</span></label>'
            '<input type="password" name="new_passcode" autocomplete="off">'
            '<label style="font-weight:400;color:#cfe0f2"><input type="checkbox" name="remove_pin" value="on"> remove passcode (leave Settings open)</label>'
            '<br><button type="submit" class="submit">Update passcode</button>'
            '<a href="/settings/lock" class="hint" style="margin-left:12px">Lock now</a>'
            '</form></details>')
    else:
        passcode_box = (
            '<details class="pcbox"><summary>Set a passcode</summary>'
            '<form method="POST" action="/settings/passcode" class="sec" style="margin-top:10px" autocomplete="off">'
            '<div class="note">No passcode set \u2014 anyone on the LAN can change settings.</div>'
            '<label>New passcode</label><input type="password" name="new_passcode" autocomplete="off">'
            '<br><button type="submit" class="submit">Set passcode</button>'
            '</form></details>')

    return (
        '<main><h1>Settings</h1>' + banner +
        '<form method="POST" action="/settings">'
        # ---- Market Monitor ----
        '<div class="sec"><h2>Market Monitor — stations</h2>'
        '<div class="tscroll"><table><tr><th>Station</th><th>Watch URL</th><th>Group</th><th>Breaking schedule</th></tr>'
        + rows + '</table></div>'
        '<div class="note">To remove a station, clear its name. Station-list and pinned changes take effect when the app restarts; everything else applies right away.</div>'
        '<div class="row" style="margin-top:12px">'
        '<div><label>Pinned station</label><select name="pinned_station">' + pinned_opts + '</select></div>'
        '<div><label>Check interval (seconds)</label><input type="text" name="check_seconds" value="' + esc(m.get("check_seconds", 90)) + '"></div>'
        '<div><label>Daily rollup email</label><br><label style="font-weight:400;color:#cfe0f2"><input type="checkbox" name="daily_rollup" value="on"' + rollup_checked + '> send at local midnight</label></div>'
        '</div>'
        '<label>Alert recipients (comma-separated)</label><input type="text" name="alert_recipients" value="' + esc(recips) + '">'
        '<div class="note">Email only sends if SMTP is configured in market_monitor.py; recipients + rollup are read live.</div>'
        '</div>'
        # ---- Post-Show Report ----
        '<div class="sec"><h2>Post-Show Report — shows &amp; categories</h2>'
        '<div class="row">' + shift_fields + '</div>'
        '<label>Issue categories (comma-separated)</label><input type="text" name="categories" value="' + esc(", ".join(r.get("categories", []))) + '">'
        '<label>Positions (comma-separated)</label><input type="text" name="positions" value="' + esc(", ".join(r.get("positions", []))) + '">'
        '<label style="margin-top:14px">Systems by category <span class="hint">(comma-separated; the System field on the form uses these, and \u201c(other / not listed)\u201d is always offered)</span></label>'
        '<div class="row">' + sys_fields + '</div>'
        '<div class="row" style="margin-top:6px"><div><label>Repeat-flag threshold (times in 30 days)</label>'
        '<input type="text" name="repeat_threshold" value="' + esc(r.get("repeat_threshold", REPEAT_THRESHOLD)) + '"></div></div>'
        '</div>'
        # ---- Maintenance ----
        '<div class="sec"><h2>Maintenance — areas</h2>'
        '<label>Areas (comma-separated) <span class="hint">used by the task form</span></label>'
        '<input type="text" name="maint_areas" value="' + esc(", ".join((config_store.get_section("maintenance").get("areas") or MAINT_AREAS))) + '">'
        '</div>'
        # ---- Backups ----
        '<div class="sec"><h2>Backups — reports database</h2>'
        '<label style="font-weight:400;color:#cfe0f2"><input type="checkbox" name="backups_enabled" value="on"' + bkup_checked + '> nightly backup on</label>'
        '<div class="row" style="margin-top:6px"><div><label>Keep last (days)</label>'
        '<input type="text" name="keep_days" value="' + esc(bk.get("keep_days", 14)) + '"></div></div>'
        '<div class="note">Last backup: ' + esc(last_name) + ' \u00b7 ' + str(last_n) + ' kept \u00b7 saved to the backups/ folder on this PC.</div>'
        '<div class="acts" style="padding-top:10px">'
        '<button type="submit" name="action" value="backup" class="btn pri">Back up now</button>'
        '<a class="btn gho" href="/backup/latest">Download latest</a></div>'
        '</div>'
        '<button type="submit" name="action" value="save" class="submit">Save settings</button>'
        '</form>'
        + passcode_box +
        '</main>'
    )


def maintenance_subnav(active):
    def cls(n):
        return ' class="on"' if n == active else ""
    return ('<div class="subnav">'
            '<a href="/maintenance"' + cls("due") + '>Due</a>'
            '<a href="/maintenance/calendar"' + cls("cal") + '>Calendar</a>'
            '<a href="/maintenance/all"' + cls("all") + '>All tasks</a></div>')


def _rbadge(recurrence):
    kind, _, param = (recurrence or "").partition(":")
    if kind == "weekly":
        return '<span class="rbadge b-weekly">weekly \u00b7 %s</span>' % esc(param)
    if kind == "monthly":
        return '<span class="rbadge b-monthly">monthly</span>'
    return '<span class="rbadge b-daily">daily</span>'


def _task_row(t, st):
    state = st["state"]; eff = st["effective_due"]
    odcls = " od" if state == "overdue" else ""
    if state == "today":
        due = "due today"
    elif state == "overdue":
        due = "due %s \u00b7 %d day%s late" % (eff, st["days_late"], "" if st["days_late"] == 1 else "s")
    else:
        due = ("due %s" % eff) if eff else "no upcoming date"
    last = ("last done %s" % st["last_done"]) if st["last_done"] else "never done"
    who = ('<span>\u00b7 %s</span>' % esc(t["assignee"])) if t.get("assignee") else ""
    return (
        '<form method="POST" action="/maintenance/done" class="task%s">'
        '<input type="hidden" name="task_id" value="%d">'
        '<button type="submit" class="cbx" title="mark done"></button>'
        '<div class="tbody"><div class="tname"><a class="hlink" href="/maintenance/task?id=%d">%s</a></div>'
        '<div class="tmeta">%s<span class="area">%s</span><span class="due">%s</span>%s<span>%s</span></div>'
        '</div></form>'
        % (odcls, t["id"], t["id"], esc(t["name"]), _rbadge(t["recurrence"]),
           esc(t.get("area", "")), esc(due), who, esc(last)))


def _done_row(t):
    comp = mnt.todays_completion(t["id"])
    when = ""
    if comp:
        import datetime as _dt
        tm = _dt.datetime.fromtimestamp(comp["done_at"]).strftime("%I:%M %p").lstrip("0")
        who = comp.get("who") or "\u2014"
        when = '<span class="donemeta">done %s by %s</span>' % (esc(tm), esc(who))
    return (
        '<div class="task done">'
        '<div class="cbx on"></div>'
        '<div class="tbody"><div class="tname"><a class="hlink" href="/maintenance/task?id=%d">%s</a></div>'
        '<div class="tmeta">%s<span class="area">%s</span>%s</div></div>'
        '<form method="POST" action="/maintenance/undo" class="undoform">'
        '<input type="hidden" name="task_id" value="%d"><button type="submit" class="undo">undo</button></form>'
        '</div>'
        % (t["id"], esc(t["name"]), _rbadge(t["recurrence"]), esc(t.get("area", "")), when, t["id"]))


def maintenance_due_body():
    today = date.today()
    sts = mnt.all_status(today)
    groups = {"overdue": [], "today": [], "week": [], "month": [], "later": []}
    done_today = []
    for t, st in sts:
        if st["last_done"] == today:                 # handled today -> Done today only
            done_today.append((t, st))
            continue
        eff, state = st["effective_due"], st["state"]
        if state == "overdue":
            groups["overdue"].append((t, st))
        elif state == "today":
            groups["today"].append((t, st))
        elif eff is None:
            groups["later"].append((t, st))
        elif (eff - today).days <= 7:
            groups["week"].append((t, st))
        elif eff.month == today.month and eff.year == today.year:
            groups["month"].append((t, st))
        else:
            groups["later"].append((t, st))
    for g in groups.values():
        g.sort(key=lambda ts: ts[1]["effective_due"] or date.max)
    done_today.sort(key=lambda ts: mnt.todays_completion(ts[0]["id"])["done_at"] if mnt.todays_completion(ts[0]["id"]) else 0)

    n_od, n_td, n_done = len(groups["overdue"]), len(groups["today"]), len(done_today)
    summary = []
    if n_od:
        summary.append('<b class="r">%d overdue</b>' % n_od)
    summary.append("%d due today" % n_td)
    summary.append(today.strftime("%a, %b ") + str(today.day))

    out = ['<main><div class="tophead" style="display:flex;align-items:center">'
           '<div><h1>Maintenance</h1><div class="sub">' + " \u00b7 ".join(summary) + '</div></div>'
           '<a class="btn pri" style="margin-left:auto" href="/maintenance/new">+ Add task</a></div>']

    # progress toward today's load (things due today/overdue + things already done today)
    total_today = n_done + n_od + n_td
    if total_today:
        pct = round(100 * n_done / total_today)
        out.append('<div class="prog"><div class="pbar"><span style="width:%d%%"></span></div>'
                   '<div class="ptext">%d of %d handled today</div></div>' % (pct, n_done, total_today))

    if not sts:
        out.append('<p class="hint">No maintenance tasks yet. Add one to start the schedule.</p></main>')
        return maintenance_subnav("due") + "".join(out)

    for key, label, cls in [("overdue", "Overdue", " od"), ("today", "Today", ""),
                            ("week", "This week", ""), ("month", "This month", ""), ("later", "Later", "")]:
        if groups[key]:
            out.append('<div class="grp%s">%s</div>' % (cls, label))
            for t, st in groups[key]:
                out.append(_task_row(t, st))
    if done_today:
        out.append('<div class="grp done">\u2713 Done today</div>')
        for t, st in done_today:
            out.append(_done_row(t))
    out.append('</main>')
    return maintenance_subnav("due") + "".join(out)


def maintenance_calendar_body(y, m):
    cal = calendar.Calendar(firstweekday=6)   # Sunday first
    weeks = cal.monthdayscalendar(y, m)
    occ = mnt.month_occurrences(y, m)
    today = date.today()
    # overdue effective dates (to flag on the grid)
    od = {}
    for t, st in mnt.all_status(today):
        if st["state"] == "overdue" and st["effective_due"]:
            od[(t["id"], st["effective_due"])] = True
    prev = (y - 1, 12) if m == 1 else (y, m - 1)
    nxt = (y + 1, 1) if m == 12 else (y, m + 1)
    head = ('<main><div class="calhead"><h1>%s %d</h1>'
            '<div class="cnav"><a href="/maintenance/calendar?y=%d&m=%d">\u2039</a>'
            '<a class="wide" href="/maintenance/calendar">Today</a>'
            '<a href="/maintenance/calendar?y=%d&m=%d">\u203a</a></div></div>'
            % (calendar.month_name[m], y, prev[0], prev[1], nxt[0], nxt[1]))
    dows = "".join('<div class="dow">%s</div>' % d for d in ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
    cells = ""
    for week in weeks:
        for dnum in week:
            if dnum == 0:
                cells += '<div class="cell pad"></div>'
                continue
            is_today = (y == today.year and m == today.month and dnum == today.day)
            tasks = occ.get(dnum, [])
            daily = [t for t in tasks if (t["recurrence"] or "").startswith("daily")]
            others = [t for t in tasks if not (t["recurrence"] or "").startswith("daily")]
            chips = ""
            if daily:
                chips += '<span class="cchip cc-daily">\u2022 daily \u00d7%d</span>' % len(daily)
            for t in others[:3]:
                thisdate = date(y, m, dnum)
                cc = "cc-od" if od.get((t["id"], thisdate)) else ("cc-month" if (t["recurrence"] or "").startswith("monthly") else "cc-week")
                lbl = esc(t["name"]) + (" (late)" if od.get((t["id"], thisdate)) else "")
                chips += '<span class="cchip %s">%s</span>' % (cc, lbl)
            cells += ('<div class="cell%s"><div class="dnum">%d%s</div>%s</div>'
                      % (" today" if is_today else "", dnum, " \u00b7 today" if is_today else "", chips))
    return (maintenance_subnav("cal") + head + '<div class="cgrid">' + dows + cells + '</div></main>')


def maintenance_add_body():
    today = date.today().isoformat()
    area_opts = _options(MAINT_AREAS)
    prio_opts = _options(MAINT_PRIORITIES)
    dows = "".join('<label class="dowchip"><input type="checkbox" name="rec_days" value="%s"%s><span>%s</span></label>'
                   % (d, " checked" if d == date.today().strftime("%a") else "", d)
                   for d in ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
    return (
        maintenance_subnav("") +
        '<main><h1>New maintenance task</h1>'
        '<form method="POST" action="/maintenance/new" class="card">'
        '<label>Task</label><input type="text" name="name" required>'
        '<div class="row">'
        '<div><label>Area</label><select name="area">' + area_opts + '</select></div>'
        '<div><label>Assigned to <span class="hint">(optional)</span></label><input type="text" name="assignee"></div>'
        '</div>'
        '<label>Repeats</label>'
        '<input type="hidden" name="rec_kind" id="reckind" value="daily">'
        '<div class="seg">'
        '<button type="button" class="on" id="k-daily" onclick="pickKind(\'daily\')">Daily</button>'
        '<button type="button" id="k-weekly" onclick="pickKind(\'weekly\')">Weekly</button>'
        '<button type="button" id="k-monthly" onclick="pickKind(\'monthly\')">Monthly</button>'
        '</div>'
        '<div class="subopt" id="wk" style="display:none"><label style="margin-top:0">On which day(s)</label>'
        '<div class="dows">' + dows + '</div></div>'
        '<div class="subopt" id="mo" style="display:none"><label style="margin-top:0">Day of the month</label>'
        '<input type="text" name="rec_monthday" value="1" style="max-width:90px"></div>'
        '<div class="row" style="margin-top:12px">'
        '<div><label>Starts</label><input type="date" name="start_date" value="' + today + '"></div>'
        '<div><label>Priority</label><select name="priority">' + prio_opts + '</select></div>'
        '</div>'
        '<label>Notes <span class="hint">(optional)</span></label><textarea name="notes" rows="2"></textarea>'
        '<br><button type="submit" class="submit">Add task</button>'
        '</form></main>'
        '<script>'
        'function pickKind(k){document.getElementById("reckind").value=k;'
        'var ks=["daily","weekly","monthly"];for(var i=0;i<ks.length;i++){document.getElementById("k-"+ks[i]).className=(ks[i]===k?"on":"");}'
        'document.getElementById("wk").style.display=(k==="weekly")?"":"none";'
        'document.getElementById("mo").style.display=(k==="monthly")?"":"none";}'
        '</script>'
    )


def maintenance_all_body():
    today = date.today()
    sts = mnt.all_status(today)
    out = [maintenance_subnav("all"),
           '<main><div class="tophead" style="display:flex;align-items:center">'
           '<div><h1>All tasks</h1><div class="sub">%d active task%s</div></div>'
           '<a class="btn pri" style="margin-left:auto" href="/maintenance/new">+ Add task</a></div>'
           % (len(sts), "" if len(sts) == 1 else "s")]
    out.append('<div class="card"><div class="tscroll"><table>'
               '<tr><th>Task</th><th>Area</th><th>Repeats</th><th>Assigned</th>'
               '<th>Next due</th><th>Last done</th><th></th></tr>')
    if not sts:
        out.append('<tr><td colspan="7" style="color:#8ba3bd">No tasks yet.</td></tr>')
    for t, st in sts:
        eff = st["effective_due"]
        duetxt = "overdue %s" % eff if st["state"] == "overdue" else ("today" if st["state"] == "today" else (str(eff) if eff else "\u2014"))
        last = st["last_done"] or "never"
        out.append('<tr><td class="sh"><a class="hlink" href="/maintenance/task?id=%d">%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
                   '<td><form method="POST" action="/maintenance/done" style="display:inline">'
                   '<input type="hidden" name="task_id" value="%d">'
                   '<button class="pill" type="submit">mark done</button></form> '
                   '<form method="POST" action="/maintenance/remove" style="display:inline" '
                   'onsubmit="return confirm(\'Remove this task?\')">'
                   '<input type="hidden" name="task_id" value="%d">'
                   '<button class="pill" type="submit">remove</button></form></td></tr>'
                   % (t["id"], esc(t["name"]), esc(t.get("area", "")), esc(mnt.describe(t["recurrence"])),
                      esc(t.get("assignee", "")), esc(duetxt), esc(str(last)), t["id"], t["id"]))
    out.append('</table></div></div></main>')
    return "".join(out)


def maintenance_task_body(t):
    st = mnt.task_status(t)
    comps = mnt.completions_for(t["id"], 100)
    today = date.today()
    # status line
    if st["state"] == "overdue":
        status = '<span class="due" style="color:#ff6b7a;font-weight:600">Overdue since %s (%d day%s)</span>' % (
            st["effective_due"], st["days_late"], "" if st["days_late"] == 1 else "s")
    elif st["state"] == "today":
        status = '<span style="color:#f2b441;font-weight:600">Due today</span>'
    else:
        status = ('Next due %s' % st["effective_due"]) if st["effective_due"] else "No upcoming date"
    if st["last_done"]:
        ago = (today - st["last_done"]).days
        serviced = "Last serviced <b>%s</b> (%s)" % (st["last_done"], "today" if ago == 0 else ("%d day%s ago" % (ago, "" if ago == 1 else "s")))
    else:
        serviced = "Never serviced yet"
    # cadence summary from history
    dates = sorted(date.fromisoformat(c["done_date"]) for c in comps)
    cadence = ""
    if len(dates) >= 2:
        gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        cadence = " \u00b7 serviced %d times \u00b7 about every %d days" % (len(dates), round(sum(gaps) / len(gaps)))
    elif len(dates) == 1:
        cadence = " \u00b7 serviced once"

    rows = ""
    if not comps:
        rows = '<tr><td colspan="3" style="color:#8ba3bd">No completions logged yet.</td></tr>'
    else:
        import datetime as _dt
        for c in comps:
            logged = _dt.datetime.fromtimestamp(c["done_at"]).strftime("%Y-%m-%d %H:%M")
            rows += '<tr><td class="sh">%s</td><td>%s</td><td style="color:#8ba3bd">%s</td></tr>' % (
                esc(c["done_date"]), esc(c["who"] or "\u2014"), esc(logged))

    notes = ('<label>Notes</label><div>%s</div>' % esc(t["notes"])) if t.get("notes") else ""
    return (
        maintenance_subnav("all") +
        '<main><a class="back" href="/maintenance/all">\u2039 Back to all tasks</a>'
        '<div class="head"><span class="nm">' + esc(t["name"]) + '</span>'
        + _rbadge(t["recurrence"]) +
        '<span class="area">' + esc(t.get("area", "")) + '</span></div>'
        '<p class="sub">' + esc(mnt.describe(t["recurrence"])) + cadence + '</p>'
        '<div class="card"><div class="row">'
        '<div><b>Status</b><br>' + status + '</div>'
        '<div><b>History</b><br>' + serviced + '</div>'
        '<div><b>Assigned</b><br>' + esc(t.get("assignee", "") or "\u2014") + '</div>'
        '<div><b>Priority</b><br>' + esc(t.get("priority", "normal")) + '</div>'
        '</div>' + notes + '</div>'
        # record a completion (today or a past date)
        '<div class="card"><h2>Log a completion</h2>'
        '<form method="POST" action="/maintenance/done"><input type="hidden" name="task_id" value="' + str(t["id"]) + '">'
        '<input type="hidden" name="back" value="task">'
        '<div class="row"><div><label>Date done</label><input type="date" name="done_date" value="' + today.isoformat() + '"></div>'
        '<div><label>By</label><input type="text" name="who" value="' + esc(WHO) + '"></div></div>'
        '<br><button type="submit" class="submit">Log completion</button>'
        '<span class="hint" style="margin-left:10px">Use an earlier date to backfill.</span>'
        '</form></div>'
        '<h2>Completion history</h2>'
        '<div class="card"><div class="tscroll"><table>'
        '<tr><th>Date done</th><th>By</th><th>Logged at</th></tr>' + rows + '</table></div></div>'
        '</main>'
    )


def monitor_page():
    dash = mon.DASH
    extra_css = ("<style>" + NAV_CSS +
                 " body.wall .wl-hdr,body.wall .bkbanner{display:none!important}"
                 "</style>")
    dash = dash.replace("</head>", extra_css + "</head>", 1)
    dash = dash.replace("<body>", "<body>" + nav_html("monitor") + NAV_SCRIPT, 1)
    return dash


# --------------------------------- server ----------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cookie(self, name):
        for part in (self.headers.get("Cookie", "") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return ""

    def _authed(self):
        return valid_session(self._cookie("wlwt_set"))

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, location, extra_headers=None):
        self.send_response(303)
        self.send_header("Location", location)
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        try:
            if path == "/" or path == "/index.html":
                return self._send(200, page("WLWT Newsroom Tools", "home", home_body()))
            if path == "/monitor":
                return self._send(200, monitor_page())
            if path == "/market_status.json":
                with mon.LOCK:
                    body = json.dumps(mon.STATE)
                return self._send(200, body, "application/json")
            if path.startswith("/snap/"):
                fn = os.path.basename(path[len("/snap/"):])
                fp = os.path.join(mon.SNAP_DIR, fn)
                if os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        return self._send(200, f.read(), "image/jpeg")
                return self._send(404, b"", "text/plain")
            if path == "/focus":
                q = parse_qs(p.query)
                st = q.get("station", [""])[0]
                with mon.LOCK:
                    mon.STATE["focus"] = st if st in mon.STATIONS else ""
                    cur = mon.STATE["focus"]
                    mon.write_status()
                return self._send(200, json.dumps({"ok": True, "focus": cur}), "application/json")
            if path == "/history":
                with mon.LOCK:
                    payload = {"now": int(time.time()), "retain_hours": mon.RETAIN_HOURS,
                               "stations": {n: list(mon.HISTORY.get(n, [])) for n in mon.STATIONS}}
                return self._send(200, json.dumps(payload), "application/json")
            if path in ("/reports", "/reports/", "/reports/new"):
                return self._send(200, page("Post-show report", "reports", new_report_body()))
            if path == "/reports/trends":
                return self._send(200, page("Trends", "reports", trends_body()))
            if path == "/settings":
                if pin_is_set() and not self._authed():
                    return self._send(200, page("Settings", "settings", settings_lock_body()))
                q = parse_qs(p.query)
                saved = q.get("saved", [""])[0]
                error = "No backups yet — use “Back up now” first." if q.get("err", [""])[0] == "nobackup" else ""
                return self._send(200, page("Settings", "settings", settings_body(saved=saved, error=error)))
            if path == "/settings/lock":
                tok = self._cookie("wlwt_set")
                SESSIONS.pop(tok, None)
                return self._redirect("/settings", [("Set-Cookie", "wlwt_set=; Path=/; Max-Age=0")])
            if path == "/backup/latest":
                files = _list_backups()
                if not files:
                    return self._redirect("/settings?err=nobackup")
                fp = files[-1]
                with open(fp, "rb") as fh:
                    data = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(fp))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                return
            if path == "/reports/system":
                q = parse_qs(p.query)
                return self._send(200, page("System", "reports",
                                            system_view_body(q.get("category", [""])[0], q.get("system", [""])[0])))
            if path == "/maintenance" or path == "/maintenance/":
                return self._send(200, page("Maintenance", "maintenance", maintenance_due_body()))
            if path == "/maintenance/calendar":
                q = parse_qs(p.query)
                today = date.today()
                try:
                    y = int(q.get("y", [today.year])[0]); m = int(q.get("m", [today.month])[0])
                    if not (1 <= m <= 12):
                        y, m = today.year, today.month
                except ValueError:
                    y, m = today.year, today.month
                return self._send(200, page("Maintenance calendar", "maintenance", maintenance_calendar_body(y, m)))
            if path == "/maintenance/all":
                return self._send(200, page("All tasks", "maintenance", maintenance_all_body()))
            if path == "/maintenance/task":
                q = parse_qs(p.query)
                try:
                    tid = int(q.get("id", ["0"])[0])
                except ValueError:
                    tid = 0
                t = mnt.get_task(tid)
                if not t:
                    return self._send(404, page("Not found", "maintenance", '<main><h1>Task not found</h1><p><a href="/maintenance/all">Back</a></p></main>'))
                return self._send(200, page("Task", "maintenance", maintenance_task_body(t)))
            if path == "/maintenance/new":
                return self._send(200, page("New task", "maintenance", maintenance_add_body()))
            if path.startswith("/report/"):
                try:
                    rid = int(path[len("/report/"):])
                except ValueError:
                    return self._send(404, page("Not found", "reports", '<main><h1>Not found</h1></main>'))
                r = rdb.get_report(rid)
                if not r:
                    return self._send(404, page("Not found", "reports", '<main><h1>Report not found</h1><p><a href="/reports/trends">Back to Trends</a></p></main>'))
                return self._send(200, page("Report", "reports", report_detail_body(r)))
            return self._send(404, page("Not found", "home", '<main><h1>Page not found</h1><p><a href="/">Home</a></p></main>'))
        except Exception as exc:  # noqa: BLE001
            return self._send(500, "Server error: " + esc(type(exc).__name__))

    def _read_form(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else ""
        return parse_qs(raw, keep_blank_values=True)

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        try:
            if path in ("/reports/new", "/reports"):
                f = self._read_form()
                outcome = (f.get("outcome", ["clean"])[0]) or "clean"
                sub = {
                    "date": (f.get("date", [""])[0]) or time.strftime("%Y-%m-%d"),
                    "shift": f.get("shift", ["Morning"])[0],
                    "position": f.get("position", [""])[0],
                    "reporter": (f.get("reporter", [""])[0]).strip() or "anonymous",
                    "outcome": "issues" if outcome == "issues" else "clean",
                    "issues": [],
                }
                if sub["outcome"] == "issues":
                    shows = f.get("issue_show", []); cats = f.get("issue_category", [])
                    syss = f.get("issue_system", []); sevs = f.get("issue_severity", [])
                    airs = f.get("issue_reached", []); descs = f.get("issue_desc", [])
                    others = f.get("issue_system_other", [])
                    count = max(len(shows), len(cats), len(syss), len(sevs), len(airs), len(descs), len(others))
                    for i in range(count):
                        def g(lst):
                            return lst[i] if i < len(lst) else ""
                        sysv = g(syss).strip()
                        if sysv == "(other / not listed)":
                            sysv = g(others).strip()
                        if not (sysv or g(descs).strip() or g(cats)):
                            continue
                        sub["issues"].append({
                            "show": g(shows), "category": g(cats), "system": sysv,
                            "severity": g(sevs), "reached_air": g(airs) == "yes",
                            "description": g(descs).strip(),
                        })
                    if not sub["issues"]:
                        sub["outcome"] = "clean"
                rdb.add_submission(sub)
                return self._redirect("/reports/trends")
            if path == "/maintenance/new":
                f = self._read_form()
                name = (f.get("name", [""])[0]).strip()
                if not name:
                    return self._redirect("/maintenance/new")
                kind = f.get("rec_kind", ["daily"])[0]
                start = (f.get("start_date", [""])[0]) or date.today().isoformat()
                if kind == "weekly":
                    days = [d for d in f.get("rec_days", []) if d in mnt.WEEK]
                    if not days:
                        days = [date.fromisoformat(start).strftime("%a")]
                    rec = "weekly:" + ",".join(days)
                elif kind == "monthly":
                    try:
                        dd = min(31, max(1, int(f.get("rec_monthday", ["1"])[0])))
                    except ValueError:
                        dd = 1
                    rec = "monthly:%d" % dd
                else:
                    rec = "daily"
                mnt.add_task({"name": name, "area": f.get("area", [""])[0],
                              "assignee": (f.get("assignee", [""])[0]).strip(),
                              "recurrence": rec, "start_date": start,
                              "priority": f.get("priority", ["normal"])[0],
                              "notes": (f.get("notes", [""])[0]).strip()})
                return self._redirect("/maintenance")
            if path == "/maintenance/done":
                f = self._read_form()
                try:
                    tid = int(f.get("task_id", ["0"])[0])
                except (ValueError, TypeError):
                    tid = 0
                if tid:
                    who = (f.get("who", [WHO])[0]).strip() or WHO
                    dd = (f.get("done_date", [""])[0]).strip() or None
                    mnt.add_completion(tid, who=who, on_date=dd)
                if f.get("back", [""])[0] == "task" and tid:
                    return self._redirect("/maintenance/task?id=%d" % tid)
                return self._redirect("/maintenance")
            if path == "/maintenance/undo":
                f = self._read_form()
                try:
                    tid = int(f.get("task_id", ["0"])[0])
                except (ValueError, TypeError):
                    tid = 0
                if tid:
                    mnt.delete_todays_completions(tid)
                return self._redirect("/maintenance")
            if path == "/maintenance/remove":
                f = self._read_form()
                try:
                    mnt.update_task(int(f.get("task_id", ["0"])[0]), {"active": 0})
                except (ValueError, TypeError):
                    pass
                return self._redirect("/maintenance/all")
            if path == "/settings/unlock":
                f = self._read_form()
                if check_pin(f.get("passcode", [""])[0]):
                    tok = new_session()
                    return self._redirect("/settings",
                                          [("Set-Cookie", "wlwt_set=%s; Path=/; HttpOnly; SameSite=Lax" % tok)])
                return self._send(200, page("Settings", "settings",
                                            settings_lock_body(error="Wrong passcode.")))
            if path == "/settings/passcode":
                # must be unlocked to be here at all
                if pin_is_set() and not self._authed():
                    return self._send(200, page("Settings", "settings", settings_lock_body()))
                f = self._read_form()
                # changing/removing an existing passcode requires the current one
                if pin_is_set() and not check_pin(f.get("cur_passcode", [""])[0]):
                    return self._send(200, page("Settings", "settings",
                                                settings_body(error="Current passcode is wrong \u2014 passcode unchanged.")))
                if "remove_pin" in f:
                    _set_pin("")
                    return self._redirect("/settings?saved=pw")
                newpw = f.get("new_passcode", [""])[0].strip()
                if newpw:
                    _set_pin(newpw)
                    if not self._authed():
                        # set from an open (no-passcode) state -> lock immediately
                        return self._redirect("/settings",
                                              [("Set-Cookie", "wlwt_set=; Path=/; Max-Age=0")])
                return self._redirect("/settings?saved=pw")
            if path == "/settings":
                f = self._read_form()
                action = f.get("action", ["save"])[0]
                # authorized by an unlocked session, or (fallback) a correct passcode field
                authorized = (not pin_is_set()) or self._authed() or check_pin(f.get("passcode", [""])[0])
                if not authorized:
                    return self._send(200, page("Settings", "settings",
                                                settings_lock_body(error="Settings are locked.")))
                if action == "backup":
                    do_backup()
                    return self._redirect("/settings?saved=backup")
                # ---- save ----
                stored = config_store.get_section("monitor") or {}
                old_times = {s.get("name"): s.get("times", {}) for s in stored.get("stations", [])}
                names = f.get("st_name", []); urls = f.get("st_url", [])
                groups = f.get("st_group", []); scheds = f.get("st_sched", [])
                stations = []
                for i in range(len(names)):
                    nm = names[i].strip()
                    if not nm:
                        continue
                    grp = (groups[i].strip() if i < len(groups) else "") or "Cincinnati market"
                    sched = (scheds[i] if i < len(scheds) else "off") == "on"
                    stations.append({"name": nm,
                                     "url": (urls[i].strip() if i < len(urls) else ""),
                                     "group": grp, "use_schedule": sched,
                                     "times": old_times.get(nm, {})})
                group_order = []
                for s in stations:
                    if s["group"] not in group_order:
                        group_order.append(s["group"])
                try:
                    chk = max(15, int(f.get("check_seconds", ["90"])[0]))
                except Exception:  # noqa: BLE001
                    chk = 90
                rollup = "daily_rollup" in f
                recips = [x.strip() for x in f.get("alert_recipients", [""])[0].split(",") if x.strip()]
                config_store.set_section("monitor", {
                    "check_seconds": chk, "pinned_station": f.get("pinned_station", [""])[0],
                    "group_order": group_order or stored.get("group_order", ["Cincinnati market"]),
                    "daily_rollup": rollup, "alert_recipients": recips, "stations": stations})
                mon.CHECK_SECONDS = chk
                mon.DAILY_ROLLUP = rollup
                if recips:
                    mon.MAIL_TO = recips
                with mon.LOCK:
                    mon.STATE["check_seconds"] = chk
                shows = {}
                for block in (config_store.get_section("reports").get("shows_by_shift") or SHOWS_BY_SHIFT):
                    val = f.get("shift_" + block, [""])[0]
                    shows[block] = [x.strip() for x in val.split(",") if x.strip()]
                cats = [x.strip() for x in f.get("categories", [""])[0].split(",") if x.strip()]
                poss = [x.strip() for x in f.get("positions", [""])[0].split(",") if x.strip()]
                try:
                    thr = max(1, int(f.get("repeat_threshold", ["3"])[0]))
                except Exception:  # noqa: BLE001
                    thr = 3
                stored_r = config_store.get_section("reports")
                new_sys = {}
                for cat in (cats or CATEGORIES):
                    key = "sys__" + cat
                    if key in f:
                        new_sys[cat] = [x.strip() for x in f.get(key, [""])[0].split(",") if x.strip()]
                    else:
                        new_sys[cat] = (stored_r.get("systems_by_category") or {}).get(cat, [])
                config_store.set_section("reports", {
                    "shows_by_shift": shows or SHOWS_BY_SHIFT, "categories": cats or CATEGORIES,
                    "positions": poss or POSITIONS, "repeat_threshold": thr,
                    "systems_by_category": new_sys})
                load_reports_config()
                # ---- maintenance areas ----
                mareas = [x.strip() for x in f.get("maint_areas", [""])[0].split(",") if x.strip()]
                config_store.set_section("maintenance", {"areas": mareas or MAINT_AREAS})
                load_maintenance_config()
                site = config_store.get_section("site")
                site["backups"] = {"enabled": "backups_enabled" in f,
                                   "keep_days": max(1, int(f.get("keep_days", ["14"])[0])) if f.get("keep_days", ["14"])[0].strip().isdigit() else 14}
                config_store.set_section("site", site)
                return self._redirect("/settings?saved=1")
            if path.startswith("/report/"):
                try:
                    rid = int(path[len("/report/"):])
                except ValueError:
                    return self._send(404, b"", "text/plain")
                f = self._read_form()
                rdb.update_report(rid,
                                  status=f.get("status", ["open"])[0],
                                  root_cause=f.get("root_cause", [""])[0])
                return self._redirect("/report/%d" % rid)
            return self._send(404, b"", "text/plain")
        except Exception as exc:  # noqa: BLE001
            return self._send(500, "Server error: " + esc(type(exc).__name__))


def run():
    rdb.init_db()
    mnt.init_db()
    load_site_config()
    mon.start_engine(serve_http=False)
    threading.Thread(target=mon.capture_loop, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    print("WLWT Newsroom Tools on http://localhost:%d/  (monitor at /monitor)" % PORT)
    print("Leave this window open. Press Ctrl+C to stop.")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    run()
