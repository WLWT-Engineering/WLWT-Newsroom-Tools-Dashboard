"""
Cincinnati Market Monitor — competitor "who's on / what's on" board + alerts

Watches several stations' live pages on a loop and shows, on a networked
dashboard, which are LIVE right now. If a station has scheduled newscast times
listed, a live detection OUTSIDE those times is flagged as "off-schedule"
(possible breaking news) and can fire an alert.

Same foundation as the stream watchdog: Playwright checks (no custom JavaScript
driving the sites), a small local web server for the dashboard, and email /
Teams-Slack alerts.

READ THE NOTES:
- Stations that stream 24/7 are ALWAYS "live", so the off-schedule/breaking flag
  is meaningless for them — leave their "times" list empty to just show LIVE/OFF.
- WLKY (Louisville) and WTHR (Indianapolis) are OTHER markets, included here for
  regional awareness — remove them if you only want the Cincinnati market.
- Each station's site differs; verify each URL (open the site, find "Watch Live")
  and tune detection if a tile is wrong. WLKY is a Hearst site like WLWT, so its
  /nowcast page behaves like the one you already tuned.
"""

import os
import re
import sys
import json
import time
import smtplib
import logging
import threading
import urllib.request
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from playwright.sync_api import sync_playwright

import config_store

# ============================ CONFIG ============================
# For each station:  "url" = its Watch-Live page; "times" = a dict of newscast
# start times (24h, local) by day-type: "weekday", "saturday", "sunday".
# A day-type left OUT entirely means "no schedule data for that day" -> the
# station just shows LIVE/OFF on that day, with NO breaking flag (this avoids
# false "breaking" alerts on weekends for stations we only have weekday times
# for). An empty dict {} means "24/7 or fully unknown" -> LIVE/OFF only, always.
STATIONS = {
    "WLWT 5 (NBC)": {
        "url": "https://www.wlwt.com/nowcast",
        "times": {
            "weekday":  ["04:30", "05:00", "06:00", "12:00", "16:00", "17:00",
                         "17:30", "18:00", "19:00", "23:00"],
            "saturday": ["05:00", "05:30", "06:00", "10:00", "18:00", "23:00"],
            "sunday":   ["05:00", "06:00", "07:00", "09:00", "18:00", "23:00", "23:30"],
        },
    },
    "WCPO 9 (ABC)": {
        "url": "https://www.wcpo.com/live",
        "times": {  # weekend schedule not known -> weekends show LIVE/OFF only
            "weekday": ["04:30", "05:00", "06:00", "12:00", "16:00", "17:00",
                        "18:00", "19:00", "23:00"],
        },
    },
    "WKRC 12 (CBS)": {
        "url": "https://local12.com/watch",
        "times": {  # weekend schedule not known -> weekends show LIVE/OFF only
            "weekday": ["06:00", "09:00", "12:00", "16:00", "17:00", "18:00", "23:00"],
        },
    },
    "WXIX 19 (FOX)": {
        "url": "https://www.fox19.com/livestream/",
        "times": {},  # continuous livestream page -> LIVE/OFF only, no breaking flag
    },
    "WSTR 64 (CW)": {
        "url": "https://star64.tv/watch",
        "times": {},  # continuous stream -> LIVE/OFF only, no breaking flag
    },
    "WLKY (Louisville)": {  # different market; regional awareness. Hearst, like WLWT
        "url": "https://www.wlky.com/nowcast",
        "group": "Regional",
        "times": {},  # continuous Nowcast stream -> LIVE/OFF only, no breaking flag
    },
    "WTHR (Indianapolis)": {  # different market; regional awareness
        "url": "https://www.wthr.com/watch",
        "group": "Regional",
        "times": {},  # continuous stream -> LIVE/OFF only, no breaking flag
    },
}

CHECK_SECONDS   = 90      # how often to check each station
NEWSCAST_MINS   = 65      # a live hit within this many min after a scheduled time counts as "scheduled"
                          # (65 covers hour-long newscasts plus a few minutes' buffer)
FAIL_TOLERANCE  = 2       # require this many consecutive live-detections before flagging breaking
STATE_TOLERANCE = 2       # anti-flap: require this many consecutive consistent reads before a tile
                          # DROPS to OFF, or falls to UNKNOWN on failed loads. Flipping UP to LIVE
                          # stays instant so breaking news is never shown late. 1 = no smoothing.
REALERT_MINUTES = 20     # while still off-schedule live, remind this often (0 = once)
FOCUS_SECONDS   = 6      # when a tile is "focused" on the dashboard, re-snapshot JUST
                         # that station this often (rest stay on CHECK_SECONDS)
HEADLESS        = True

# Capture backend. "web" reads station websites (current). "tuner" (cable/air via
# ffmpeg) arrives with the hardware switch — see tuner_capture_sketch.py. The
# monitor loop talks only to the Capture interface below, so switching backends
# is a one-line change here and nothing downstream (dashboard, history, health,
# rollup, alerts) is affected.
CAPTURE_MODE    = "web"

SERVER_PORT     = 8090    # dashboard at http://THIS-PC:8090  (IT: allow inbound)
STATUS_FILE     = "market_status.json"
HISTORY_FILE    = "history.json"   # rolling per-station state-change log (survives restarts)
RETAIN_HOURS    = 48      # how long state-change history is kept (history panel + daily rollup)
DAILY_ROLLUP    = True    # at local midnight, send a summary of the day just ended
                          # (only actually sends if EMAIL_ENABLED / WEBHOOK_ENABLED)

PINNED_STATION  = "WLWT 5 (NBC)"   # always sorted first + marked "your station" (must match a STATIONS key; "" to disable)

# Dashboard sections. Each station's "group" (see STATIONS) places it in a
# labeled section; sections render in this order. A station with no "group"
# falls into the first entry. Rename these freely.
GROUP_ORDER     = ["Cincinnati market", "Regional"]

SNAPSHOTS       = True    # capture a thumbnail image of each station on every check
SNAP_DIR        = "snapshots"
SNAP_QUALITY    = 45      # JPEG quality (lower = smaller files)
VIEWPORT        = {"width": 1280, "height": 720}

EMAIL_ENABLED = False
SMTP_HOST = "smtp.yourstation.com"; SMTP_PORT = 587
SMTP_USER = ""; SMTP_PASS = ""
MAIL_FROM = "marketmonitor@yourstation.com"
MAIL_TO   = ["assignmentdesk@yourstation.com"]

WEBHOOK_ENABLED = False
WEBHOOK_URL = "https://outlook.office.com/webhook/....."
# ===============================================================

LIVE_RE  = re.compile(r"\blive\b", re.I)
PLAY_RE  = re.compile(r"\b(play|watch live|watch now|live)\b", re.I)
ERROR_RE = re.compile(r"(video (unavailable|error)|not available|can.?t be played)", re.I)

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[logging.FileHandler("market_monitor.log", encoding="utf-8"), logging.StreamHandler()])

def safe_name(name):
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") + ".jpg"


if SNAPSHOTS:
    os.makedirs(SNAP_DIR, exist_ok=True)

LOCK = threading.Lock()


def current_monitor_config():
    """The monitor's settings as a plain dict, for Settings display + seeding
    config.json. Stations keep their full schedule (`times`) plus a use_schedule
    flag, so toggling breaking-schedule off and on never loses the hours."""
    stations = []
    for name, cfg in STATIONS.items():
        times = cfg.get("times") or {}
        stations.append({"name": name, "url": cfg.get("url", ""),
                         "group": cfg.get("group", GROUP_ORDER[0]),
                         "use_schedule": bool(times), "times": times})
    return {"check_seconds": CHECK_SECONDS, "pinned_station": PINNED_STATION,
            "group_order": GROUP_ORDER, "daily_rollup": DAILY_ROLLUP,
            "alert_recipients": list(MAIL_TO), "stations": stations}


def apply_monitor_config():
    """Read config.json's 'monitor' section (seeding it from code defaults on
    first run) and apply it. Called once, before STATE is built, so station-list
    and pinned changes take effect on (re)start."""
    global CHECK_SECONDS, PINNED_STATION, GROUP_ORDER, DAILY_ROLLUP, MAIL_TO, STATIONS
    cfg = config_store.ensure_section("monitor", current_monitor_config())
    try:
        CHECK_SECONDS = int(cfg.get("check_seconds", CHECK_SECONDS))
        PINNED_STATION = cfg.get("pinned_station", PINNED_STATION)
        GROUP_ORDER = cfg.get("group_order", GROUP_ORDER) or GROUP_ORDER
        DAILY_ROLLUP = bool(cfg.get("daily_rollup", DAILY_ROLLUP))
        MAIL_TO = cfg.get("alert_recipients", MAIL_TO) or MAIL_TO
        st = cfg.get("stations")
        if st:
            new = {}
            for s in st:
                nm = (s.get("name") or "").strip()
                if not nm:
                    continue
                times = s.get("times") or {}
                new[nm] = {"url": s.get("url", ""),
                           "group": s.get("group", GROUP_ORDER[0]),
                           "times": times if s.get("use_schedule", bool(times)) else {}}
            if new:
                STATIONS = new
    except Exception as exc:  # noqa: BLE001  (bad config -> keep defaults)
        logging.warning("config apply failed, using defaults: %s", exc)


apply_monitor_config()

_PINNED = PINNED_STATION if PINNED_STATION in STATIONS else ""
STATE = {"updated": "", "updated_epoch": 0, "check_seconds": CHECK_SECONDS,
         "focus": "", "pinned": _PINNED, "groups": GROUP_ORDER, "stations": {}, "events": []}
# Order: pinned station first (dict order -> JSON order -> dashboard tile order), then the rest.
_ORDER = ([_PINNED] if _PINNED else []) + [n for n in STATIONS if n != _PINNED]
for _n in _ORDER:
    STATE["stations"][_n] = {"state": "UNKNOWN", "note": "starting up", "last_checked": "",
                             "last_live": "", "url": STATIONS[_n]["url"],
                             "group": STATIONS[_n].get("group", GROUP_ORDER[0]),
                             "snap": "", "snap_time": "", "snap_epoch": 0, "checked_epoch": 0,
                             "fails": 0, "last_good_epoch": 0,
                             "_live_streak": 0, "_off_streak": 0, "_unk_streak": 0,
                             "_last_alert_epoch": 0}


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def add_event(name, text):
    STATE["events"].insert(0, {"time": now_str(), "station": name, "text": text})
    del STATE["events"][60:]


def write_status():
    STATE["updated"] = now_str(); STATE["updated_epoch"] = int(time.time())
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(STATE, f, indent=2)
    except Exception as exc:  # noqa: BLE001
        logging.debug("write_status: %s", exc)


# ------------------------- state-change history ----------------------------
# HISTORY[name] = [{"t": epoch, "s": "LIVE|BREAKING|OFF|UNKNOWN"}, ...] oldest->newest.
# One entry per DISPLAYED state change. Everything downstream (history panel,
# per-tile health, daily rollup) is built from this, so it is capture-agnostic:
# switching to cable/air tuners feeds the same transitions in unchanged.
HISTORY = {n: [] for n in STATIONS}
LAST_ROLLUP_DATE = None  # "YYYY-MM-DD" of the last day already rolled up


def load_history():
    global LAST_ROLLUP_DATE
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for n, entries in (data.get("stations") or {}).items():
            if n in HISTORY and isinstance(entries, list):
                HISTORY[n] = [e for e in entries if isinstance(e, dict) and "t" in e and "s" in e]
        LAST_ROLLUP_DATE = (data.get("meta") or {}).get("last_rollup")
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logging.debug("load_history: %s", exc)
    _prune_history()


def save_history():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump({"meta": {"last_rollup": LAST_ROLLUP_DATE}, "stations": HISTORY}, f)
    except Exception as exc:  # noqa: BLE001
        logging.debug("save_history: %s", exc)


def _prune_history():
    cutoff = int(time.time()) - RETAIN_HOURS * 3600
    for n in HISTORY:
        h = [e for e in HISTORY[n] if e["t"] >= cutoff]
        if len(h) > 1000:
            h = h[-1000:]
        HISTORY[n] = h


def record_history(name, state):
    """Append a displayed-state change and persist. Called under LOCK."""
    HISTORY.setdefault(name, []).append({"t": int(time.time()), "s": state})
    _prune_history()
    save_history()


def segments_for(name, start, end):
    """Return on/off segments for a station within [start, end] as
    [{"s": state, "a": from_epoch, "b": to_epoch}, ...]. The state at `start`
    is carried in from the last change before the window."""
    h = HISTORY.get(name, [])
    cur = "UNKNOWN"
    for e in h:
        if e["t"] <= start:
            cur = e["s"]
        else:
            break
    segs, t = [], start
    for e in h:
        if e["t"] <= start or e["t"] >= end:
            continue
        segs.append({"s": cur, "a": t, "b": e["t"]}); t = e["t"]; cur = e["s"]
    segs.append({"s": cur, "a": t, "b": end})
    return segs


def _fmt_hm(seconds):
    m = int(seconds // 60); return "%dh %02dm" % (m // 60, m % 60)


def rollup_text(day_start, day_end):
    """Plain-text daily summary built from HISTORY over [day_start, day_end)."""
    lines = []
    total_brk = 0
    for n in STATIONS:
        segs = segments_for(n, day_start, day_end)
        live_s = sum(s["b"] - s["a"] for s in segs if s["s"] in ("LIVE", "BREAKING"))
        sessions = sum(1 for i, s in enumerate(segs)
                       if s["s"] in ("LIVE", "BREAKING") and (i == 0 or segs[i-1]["s"] not in ("LIVE", "BREAKING")))
        brk = sum(1 for i, s in enumerate(segs)
                  if s["s"] == "BREAKING" and (i == 0 or segs[i-1]["s"] != "BREAKING"))
        total_brk += brk
        span = max(1, day_end - day_start)
        pct = round(100.0 * live_s / span)
        lines.append("  %-22s live %-9s  %3d%%  sessions %d  breaking %d" %
                     (n, _fmt_hm(live_s), pct, sessions, brk))
    header = "Market Monitor - daily rollup\nDay: %s\nBreaking events today: %d\n\n" % (
        datetime.fromtimestamp(day_start).strftime("%a %b %d, %Y"), total_brk)
    return header + "\n".join(lines)


def maybe_daily_rollup():
    """Once per local day, roll up the day that just ended and (if alerts are on)
    send it. Safe to call every cycle."""
    global LAST_ROLLUP_DATE
    if not DAILY_ROLLUP:
        return
    today = datetime.now().date().isoformat()
    if LAST_ROLLUP_DATE is None:
        LAST_ROLLUP_DATE = today
        with LOCK:
            save_history()
        return
    if today != LAST_ROLLUP_DATE:
        try:
            d = datetime.strptime(LAST_ROLLUP_DATE, "%Y-%m-%d")
            start = int(d.timestamp())
            end = int((d + timedelta(days=1)).timestamp())
            with LOCK:
                txt = rollup_text(start, end)
            alert("[Market Monitor] Daily rollup " + LAST_ROLLUP_DATE, txt)
            logging.info("Daily rollup generated for %s", LAST_ROLLUP_DATE)
        except Exception as exc:  # noqa: BLE001
            logging.debug("rollup: %s", exc)
        LAST_ROLLUP_DATE = today
        with LOCK:
            save_history()


def alert(subject, body):
    if EMAIL_ENABLED:
        try:
            m = MIMEText(body); m["Subject"] = subject; m["From"] = MAIL_FROM; m["To"] = ", ".join(MAIL_TO)
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as srv:
                srv.starttls()
                if SMTP_USER:
                    srv.login(SMTP_USER, SMTP_PASS)
                srv.sendmail(MAIL_FROM, MAIL_TO, m.as_string())
            logging.info("Email alert: %s", subject)
        except Exception as exc:  # noqa: BLE001
            logging.error("email failed: %s", exc)
    if WEBHOOK_ENABLED:
        try:
            data = json.dumps({"text": f"**{subject}**\n{body}"}).encode()
            urllib.request.urlopen(urllib.request.Request(WEBHOOK_URL, data=data,
                headers={"Content-Type": "application/json"}), timeout=20)
            logging.info("Webhook alert: %s", subject)
        except Exception as exc:  # noqa: BLE001
            logging.error("webhook failed: %s", exc)


def _mark_snapshot(name, fn):
    """Record that `fn` is the current snapshot for `name` (called by any backend)."""
    with LOCK:
        s = STATE["stations"][name]
        s["snap"] = fn
        s["snap_time"] = datetime.now().strftime("%H:%M:%S")
        s["snap_epoch"] = int(time.time())


# ------------------------------ capture seam -------------------------------
# The monitor loop talks ONLY to this interface, never to Playwright/ffmpeg
# directly. A backend positions on a station, reports (live, note), and writes
# that station's snapshot. Everything downstream consumes (live, note) and the
# snapshot file, so swapping web -> cable/air tuners is just a different backend.
class Capture:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        pass

    def on_station(self, name):
        """True if the backend is already positioned on `name`, so snapshot()
        can grab a fresh frame without a full re-check (focus fast-refresh)."""
        return False

    def check(self, name):
        """Return (live, note): True live / False not-live / None couldn't tell.
        Leaves the backend positioned on `name` when possible."""
        raise NotImplementedError

    def snapshot(self, name):
        """Write the current frame for `name` to snapshots/. Returns True on success."""
        raise NotImplementedError


class WebCapture(Capture):
    """Current backend: drives a headless Chromium via Playwright, reads each
    station's Watch-Live page, and screenshots it."""

    def __init__(self):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=HEADLESS,
            args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        self._page = self._browser.new_page(viewport=VIEWPORT)
        self._url = None  # page's current URL (for on_station)

    def close(self):
        try:
            self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._pw.stop()
        except Exception:  # noqa: BLE001
            pass

    def on_station(self, name):
        return self._url is not None and self._url == STATIONS[name]["url"]

    def check(self, name):
        url = STATIONS[name]["url"]
        page = self._page
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            self._url = url
            if resp is not None and resp.status >= 400:
                return None, f"HTTP {resp.status}"
            page.wait_for_timeout(5000)
            if page.locator("video").count() > 0:
                return True, "player live"
            try:
                if page.get_by_text(LIVE_RE).count() > 0 and page.get_by_role("button", name=PLAY_RE).count() > 0:
                    return True, "live indicator"
            except Exception:  # noqa: BLE001
                pass
            return False, "no live player"
        except Exception as exc:  # noqa: BLE001
            self._url = None
            return None, f"load failed: {type(exc).__name__}"

    def snapshot(self, name):
        if not SNAPSHOTS:
            return False
        fn = safe_name(name)
        tmp = os.path.join(SNAP_DIR, fn + ".tmp")
        dst = os.path.join(SNAP_DIR, fn)
        try:
            self._page.screenshot(path=tmp, type="jpeg", quality=SNAP_QUALITY, full_page=False)
            os.replace(tmp, dst)
            _mark_snapshot(name, fn)
            return True
        except Exception as exc:  # noqa: BLE001
            logging.debug("snapshot failed for %s: %s", name, exc)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:  # noqa: BLE001
                pass
            return False


def make_capture():
    """Build the capture backend for the configured CAPTURE_MODE."""
    if CAPTURE_MODE == "web":
        return WebCapture()
    if CAPTURE_MODE == "tuner":
        raise RuntimeError(
            "CAPTURE_MODE='tuner' needs the tuner backend, which isn't installed yet "
            "(see tuner_capture_sketch.py). Set CAPTURE_MODE='web' for now.")
    raise RuntimeError("unknown CAPTURE_MODE: %r" % (CAPTURE_MODE,))


def within_schedule(times_cfg):
    """Returns True (matches a scheduled newscast today), False (live but no
    scheduled newscast right now), or None (no schedule data for today at all
    -> can't classify, so the caller should just show LIVE, no breaking flag)."""
    if not times_cfg:
        return None  # empty dict -> 24/7 or fully unknown station
    now = datetime.now()
    wd = now.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
    if wd <= 4:
        day_list = times_cfg.get("weekday")
    elif wd == 5:
        day_list = times_cfg.get("saturday")
    else:
        day_list = times_cfg.get("sunday")
    if day_list is None:
        return None  # no schedule entered for today's day-type -> don't classify
    cur = now.hour * 60 + now.minute
    for t in day_list:
        hh, mm = map(int, t.split(":"))
        start = hh * 60 + mm
        if 0 <= (cur - start) <= NEWSCAST_MINS:
            return True
    return False


def evaluate(name, live, note):
    s = STATE["stations"][name]
    s["last_checked"] = now_str()
    s["checked_epoch"] = int(time.time())
    prev = s["state"]

    # ---- health accounting (capture-agnostic: page-load fail today, grab fail on tuners) ----
    if live is None:
        s["_unk_streak"] += 1
        s["fails"] = s["_unk_streak"]
    else:
        s["_unk_streak"] = 0
        s["fails"] = 0
        s["last_good_epoch"] = int(time.time())

    # ---- decide displayed state (with anti-flap smoothing) ----
    if live is None:  # this check couldn't load / determine the feed
        s["_live_streak"] = 0
        s["_off_streak"] = 0
        if prev == "UNKNOWN" or s["_unk_streak"] >= STATE_TOLERANCE:
            s["state"] = "UNKNOWN"; s["note"] = note
        else:
            s["note"] = "check failed (%s) — holding %s %d/%d" % (
                note, prev, s["_unk_streak"], STATE_TOLERANCE)
    elif not live:  # detected NOT live
        s["_live_streak"] = 0
        s["_off_streak"] += 1
        if prev == "OFF" or s["_off_streak"] >= STATE_TOLERANCE:
            s["state"] = "OFF"; s["note"] = "off-air"
        else:
            s["note"] = "confirming off-air %d/%d" % (s["_off_streak"], STATE_TOLERANCE)
    else:  # detected live — flip UP immediately so breaking is never shown late
        s["_off_streak"] = 0
        s["_live_streak"] += 1
        s["last_live"] = now_str()
        sched = within_schedule(STATIONS[name]["times"])
        if sched is True:
            s["state"] = "LIVE"; s["note"] = "live — scheduled newscast"
        elif sched is False and s["_live_streak"] >= FAIL_TOLERANCE:
            s["state"] = "BREAKING"; s["note"] = "live OFF-SCHEDULE — possible breaking"
        else:
            s["state"] = "LIVE"; s["note"] = "live"

    # ---- transitions: history + activity log ----
    new = s["state"]
    if new != prev:
        record_history(name, new)
        if new == "OFF" and prev != "UNKNOWN":
            add_event(name, "went off-air")
        elif new == "LIVE" and prev in ("OFF", "UNKNOWN"):
            add_event(name, "came on air")

    # ---- breaking alert / re-alert (fires on first flag and every REALERT_MINUTES) ----
    if new == "BREAKING":
        due = REALERT_MINUTES > 0 and time.time() - s["_last_alert_epoch"] >= REALERT_MINUTES * 60
        if prev != "BREAKING" or due:
            s["_last_alert_epoch"] = time.time()
            add_event(name, "LIVE off-schedule — possible breaking news")
            alert(f"[BREAKING?] {name} live off-schedule",
                  f"{name} appears live at {now_str()}, outside its listed newscast times "
                  f"— possible breaking coverage.")


def refresh_focus(cap, name):
    """One fast refresh of the focused station. If the backend is already
    positioned on it, just grab a fresh frame (smoother); otherwise re-check."""
    if cap.on_station(name):
        cap.snapshot(name)
        with LOCK:
            STATE["stations"][name]["last_checked"] = now_str()
            STATE["stations"][name]["checked_epoch"] = int(time.time())
            write_status()
    else:
        live, note = cap.check(name)
        if live is not None:
            cap.snapshot(name)
        with LOCK:
            evaluate(name, live, note)
            write_status()


def focus_wait(cap):
    """Wait CHECK_SECONDS between full passes, but if a tile is focused on the
    dashboard, re-snapshot JUST that station every FOCUS_SECONDS during the wait
    so its tile updates like near-live stills. No focus -> a plain wait."""
    deadline = time.time() + CHECK_SECONDS
    while time.time() < deadline:
        with LOCK:
            foc = STATE.get("focus", "")
        if foc in STATIONS:
            refresh_focus(cap, foc)
            time.sleep(max(0.0, min(FOCUS_SECONDS, deadline - time.time())))
        else:
            time.sleep(min(1.0, max(0.0, deadline - time.time())))


DASH = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Market Monitor</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 *{box-sizing:border-box;font-family:Segoe UI,Calibri,Arial,sans-serif}
 body{margin:0;background:#0E1E33;color:#fff;padding:22px}
 h1{margin:0;font-size:26px}
 .topline{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
 .conn{font-size:12.5px;color:#8FA6BC}
 .dot{display:inline-block;width:9px;height:9px;border-radius:50%;vertical-align:middle;margin-right:5px}
 #statusstrip{display:flex;gap:8px;margin:12px 0 14px;flex-wrap:wrap}
 .cpill{border-radius:20px;padding:4px 12px;font-size:12.5px;font-weight:600;border:1px solid}
 .cp-live{background:rgba(29,185,84,.15);color:#7FD79E;border-color:rgba(29,185,84,.4)}
 .cp-brk{background:rgba(226,59,78,.15);color:#F2909A;border-color:rgba(226,59,78,.4)}
 .cp-off{background:rgba(138,138,138,.12);color:#8FA6BC;border-color:#2A425C}
 .bar{display:flex;align-items:center;gap:10px;margin-bottom:16px;flex-wrap:wrap}
 button{background:#2F80ED;color:#fff;border:none;border-radius:8px;padding:8px 16px;font-size:14px;font-weight:600;cursor:pointer;width:auto}
 button.ghost{background:transparent;color:#8FA6BC;border:1px solid #2A425C}
 button:focus-visible,.seg span:focus-visible,.sortbtn:focus-visible{outline:2px solid #2F80ED;outline-offset:2px}
 .seg{display:inline-flex;border:1px solid #2A425C;border-radius:8px;overflow:hidden}
 .seg span{padding:6px 12px;font-size:12.5px;color:#8FA6BC;cursor:pointer}
 .seg .on{background:#22415f;color:#fff}
 .sortbtn{color:#8FA6BC;border:1px solid #2A425C;border-radius:8px;padding:6px 12px;font-size:12.5px;cursor:pointer;background:transparent}
 .khint{font-size:11.5px;color:#5E7183;margin-left:auto}
 .err{display:none;background:#E23B4E;padding:12px 16px;border-radius:8px;margin-bottom:16px;font-size:14px;word-break:break-word}
 .stale{display:none;background:#8A5A00;padding:12px 16px;border-radius:8px;margin-bottom:16px;font-weight:600}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px}
 .tile{background:#16324F;border-radius:14px;padding:18px 20px;position:relative;cursor:pointer}
 .nm{font-size:18px;font-weight:600}
 .nmtext{vertical-align:middle}
 .livedot{display:none}
 .badge{float:right;font-size:13px;font-weight:700;padding:4px 13px;border-radius:20px}
 .note{font-size:14px;margin-top:10px;color:#d7e3ef}
 .meta{font-size:12px;color:#6E869C;margin-top:9px}
 .snapwrap{position:relative;margin-top:12px}
 .snapimg{width:100%;height:150px;object-fit:cover;border-radius:10px;display:block;background:#0b1626}
 .playov{position:absolute;top:0;left:0;right:0;bottom:0;display:flex;align-items:center;justify-content:center;color:rgba(255,255,255,.9);font-size:32px;pointer-events:none}
 .tile:not(.islive) .snapimg{opacity:.5;filter:grayscale(.5)}
 .tile:not(.islive) .playov{display:none}
 .tile:not(.nosnap) .playov{display:none}
 .tile.nosnap .snapimg,.tile.nosnap .playov{display:none}
 .tile.nosnap .snapwrap{height:150px;border-radius:10px;background:#12233A;display:flex;align-items:center;justify-content:center}
 .tile.nosnap .snapwrap::after{content:'no snapshot yet';color:#5E7183;font-size:13px}
 .openlive{display:inline-block;margin-top:12px;background:#1DB954;color:#0E1E33;border:none;border-radius:8px;padding:7px 13px;font-size:13.5px;font-weight:600;cursor:pointer}
 .openlive:hover{filter:brightness(1.08)}
 .tile.breaking .openlive{background:#E23B4E;color:#fff}
 .wflag{display:none}
 .confdot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#F2B441;margin-right:6px;vertical-align:middle;animation:confPulse 1s infinite}
 .tile.conf .note{color:#F2B441}
 .tile.conf .meta{display:none}
 @keyframes confPulse{0%,100%{opacity:.35}50%{opacity:1}}
 h2{font-size:13px;color:#8FA6BC;letter-spacing:1px;margin:24px 0 10px;font-weight:600}
 .ev{font-size:13px;padding:7px 0;border-bottom:1px solid #22415f;color:#d7e3ef}
 .grouphdr{grid-column:1/-1;font-size:12.5px;color:#8FA6BC;letter-spacing:1.5px;text-transform:uppercase;font-weight:600;padding:10px 2px 4px;border-top:1px solid #22415f;margin-top:4px;cursor:pointer;user-select:none}
 .grouphdr:first-child{border-top:none;margin-top:0;padding-top:0}
 .pinchip{display:none;position:absolute;top:13px;left:15px;z-index:3;background:rgba(242,193,78,.92);color:#3a2b06;font-weight:600;font-size:11px;padding:3px 9px;border-radius:20px;letter-spacing:.3px}
 .tile.pinned{border-left:4px solid #F2C14E}
 .tile.pinned .pinchip{display:block}
 .tile.pinned .nm{margin-top:22px}
 body.compact .grid{grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
 body.compact .tile{padding:12px 14px}
 body.compact .nm{font-size:15px}
 body.compact .snapimg,body.compact .tile.nosnap .snapwrap{height:96px}
 body.compact .openlive{margin-top:9px;padding:5px 11px;font-size:12.5px}
 body.compact .tile.pinned .nm{margin-top:20px}
 #wallstrap{display:none}
 #fhint{display:none}
 /* ---- Wall mode: broadcast video wall (whole frame + per-station framing) ---- */
 body.wall{padding:0;background:#000}
 body.wall .topline,body.wall #statusstrip,body.wall h2,body.wall #events,body.wall #hint,body.wall .err,body.wall .stale,body.wall .grouphdr,body.wall .conn{display:none}
 body.wall #wallstrap{display:flex;align-items:center;justify-content:space-between;background:#0b1626;padding:9px 16px;border-bottom:1px solid #1c2f47}
 body.wall .bar{position:fixed;top:6px;right:10px;margin:0;z-index:30;opacity:.12;transition:opacity .2s}
 body.wall .bar:hover{opacity:1}
 body.wall .grid{gap:6px;margin:0;height:calc(100vh - 40px);grid-auto-rows:1fr;grid-template-columns:repeat(auto-fit,minmax(30%,1fr));padding:6px;background:#000}
 body.wall .tile{border-radius:6px;padding:0;overflow:hidden;position:relative;background:#000;min-height:0;border:2px solid #2a3f57}
 body.wall .tile.islive{border-color:#1DB954}
 body.wall .note,body.wall .meta,body.wall .openlive,body.wall .wflag{display:none}
 body.wall .nm{position:absolute;top:0;left:0;right:0;bottom:auto;z-index:4;margin:0 !important;padding:6px 74px 6px 10px;font-size:14px;font-weight:500;background:rgba(6,14,26,.92);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 body.wall .livedot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#1DB954;margin-right:6px;vertical-align:middle;animation:liveDot 1.4s infinite}
 body.wall .tile:not(.islive) .livedot{display:none}
 body.wall .badge{position:absolute;top:6px;right:8px;left:auto;bottom:auto;float:none;z-index:5;font-size:10px;padding:3px 8px;border-radius:5px}
 body.wall .snapwrap{margin:0 !important;position:absolute !important;top:29px;left:0;right:0;bottom:0;height:auto !important;background:#000;display:flex;align-items:center;justify-content:center}
 body.wall .snapimg{width:100% !important;height:100% !important;object-fit:contain !important;border-radius:0 !important}
 body.wall .tile.islive .snapimg{opacity:1;filter:none}
 body.wall .tile.nosnap .snapwrap{top:29px;left:0;right:0;bottom:0;height:auto !important;border-radius:0;background:#0e1a2b}
 body.wall .pinchip{display:none !important}
 body.wall .tile.pinned::before{content:'YOURS';position:absolute;top:6px;left:8px;z-index:6;background:#F2C14E;color:#3a2b06;font-size:10px;font-weight:600;padding:3px 8px;border-radius:5px;letter-spacing:.5px}
 body.wall .tile.pinned .nm{padding-left:66px}
 body.wall .tile.breaking{border:3px solid #E23B4E;animation:wallBrk 1.1s infinite}
 @keyframes wallBrk{0%,100%{border-color:#E23B4E}50%{border-color:#ff8a97}}
 @keyframes liveDot{0%,100%{opacity:.4}50%{opacity:1}}
 body.wall.hasfocus #fhint{display:block;position:fixed;left:50%;bottom:16px;transform:translateX(-50%);z-index:40;background:rgba(14,30,51,.92);color:#cfe;padding:8px 16px;border-radius:20px;font-size:13px}
 body.wall.hasfocus .tile{display:none}
 body.wall.hasfocus .tile.focused{display:block;position:fixed;left:0;right:0;top:40px;bottom:0;z-index:15}
 body.wall.hasfocus .tile.focused .snapwrap{position:absolute !important;top:29px;left:0;right:0;bottom:0;height:auto !important}
 .tile.focused{grid-column:1 / -1;outline:2px solid #1DB954;outline-offset:-2px}
 .tile.focused .snapimg{height:min(64vh,560px)}
 @media (prefers-reduced-motion: reduce){
   .tile.breaking,body.wall .tile.breaking,.confdot,body.wall .livedot{animation:none !important}
 }
 /* per-tile health line */
 .health{display:flex;align-items:center;gap:6px;margin-top:7px;padding-top:7px;border-top:1px solid #22415f;font-size:11.5px;color:#6E869C}
 .hdot{width:8px;height:8px;border-radius:50%;flex:none;display:inline-block}
 body.compact .health{font-size:11px;margin-top:6px;padding-top:6px}
 body.wall .health{display:none}
 /* history + rollup panels */
 .panel{border:1px solid #22415f;border-radius:12px;margin-top:16px;overflow:hidden}
 .phead{display:flex;align-items:center;gap:10px;padding:12px 16px;cursor:pointer;background:#132845;user-select:none}
 .phead:hover{background:#16324f}
 .pchev{color:#8FA6BC;font-size:13px;width:14px;flex:none}
 .ptitle{font-size:13px;font-weight:600;letter-spacing:1px;text-transform:uppercase;color:#cfe0f2}
 .psum{margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
 .pchip{font-size:11.5px;border-radius:20px;padding:3px 10px;border:1px solid #2A425C;color:#8FA6BC}
 .pchip.brk{color:#F2909A;border-color:rgba(226,59,78,.4);background:rgba(226,59,78,.12)}
 .pchip.act{cursor:pointer;color:#cfe0f2}
 .pchip.act:hover{background:#16324f}
 .pbody{padding:14px 16px 16px}
 .trow{display:flex;align-items:center;gap:12px;padding:5px 0}
 .tnm{width:150px;flex:none;font-size:13px;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .tbar{flex:1;height:18px;border-radius:4px;overflow:hidden;display:flex;background:#0b1626;border:1px solid #22415f}
 .tseg{height:100%}
 .tstat{width:120px;flex:none;text-align:right;font-size:12px;color:#8FA6BC}
 .cdot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:7px;vertical-align:middle}
 .chg{font-size:12.5px;padding:6px 0;border-bottom:1px solid #22415f}
 .mcard{background:#132845;border-radius:10px;padding:11px 14px}
 .mcard .lab{font-size:11.5px;color:#8FA6BC}
 .mcard .val{font-size:20px;font-weight:500;margin-top:2px}
 .rtab{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:6px}
 .rtab th{text-align:left;color:#8FA6BC;font-weight:500;font-size:11.5px;padding:7px 8px;border-bottom:1px solid #2a4460}
 .rtab td{padding:7px 8px;border-bottom:1px solid #1c3350;color:#d7e3ef}
 .rtab td.n{color:#fff}
 body.wall .panel{display:none}
</style></head><body>
<div class="topline"><h1>Channel 5 Market Monitor</h1><div class="conn" id="conn">connecting to monitor\u2026</div></div>
<div id="statusstrip"></div>
<div class="err" id="err"></div>
<div class="stale" id="stale"></div>
<div class="bar">
 <button id="reload">\u21bb Reload now</button>
 <button id="wall" class="ghost">Wall mode</button>
 <span class="seg" id="sizeseg"><span data-size="compact" tabindex="0">Compact</span><span data-size="large" class="on" tabindex="0">Large</span></span>
 <span class="sortbtn" id="sortbtn" tabindex="0">Sort: default</span>
 <span class="khint">F wall \u00b7 R reload \u00b7 1\u20139 focus \u00b7 Esc back</span>
 <span id="hint" style="display:none"></span>
</div>
<div id="wallstrap">
 <div style="font-size:14px;font-weight:600;letter-spacing:1.5px;text-transform:uppercase;color:#cfe0f2">Channel 5 \u00b7 Market Monitor</div>
 <div style="display:flex;gap:14px;align-items:center;font-size:12.5px">
  <span style="color:#7FD79E"><span class="dot" style="background:#1DB954"></span><span id="ws-live">0</span> live</span>
  <span style="color:#F2909A"><span class="dot" style="background:#E23B4E"></span><span id="ws-brk">0</span> breaking</span>
  <span style="color:#8FA6BC"><span class="dot" style="background:#2A425C"></span><span id="ws-off">0</span> off</span>
  <span id="wclock" style="color:#fff;font-weight:600;font-variant-numeric:tabular-nums"></span>
 </div>
</div>
<div class="grid" id="grid"></div>
<div id="fhint">Focused \u00b7 fast refresh \u2014 click the tile or press Esc to exit</div>
<div id="historyPanel" class="panel">
 <div class="phead" id="histHead"><span class="pchev" id="histChev">\u25be</span><span class="ptitle">Station history</span>
  <span class="psum"><span class="pchip act" id="histWin">last 6h</span><span class="pchip" id="histBrk" style="display:none"></span><span class="pchip" id="histChg"></span></span></div>
 <div class="pbody" id="histBody"></div>
</div>
<div id="rollupPanel" class="panel">
 <div class="phead" id="rollHead"><span class="pchev" id="rollChev">\u25be</span><span class="ptitle" id="rollTitle">Daily rollup</span>
  <span class="psum"><span class="pchip" id="rollBrk" style="display:none"></span></span></div>
 <div class="pbody" id="rollBody"></div>
</div>
<script>
var OPEN_URLS={}, SNAP_OF={}, FOCUS_NAME='';
var TILES={};                 // station name -> tile element (persistent)
var LAST=null, LAST_UP=0, FETCH_T=0;
function loadPref(k,dv){ try{ var v=localStorage.getItem(k); return v===null?dv:v; }catch(e){ return dv; } }
function savePref(k,v){ try{ localStorage.setItem(k,v); }catch(e){} }
function loadColl(){ try{ var v=localStorage.getItem('mm_collapsed'); return v?JSON.parse(v):{}; }catch(e){ return {}; } }
function saveColl(){ try{ localStorage.setItem('mm_collapsed',JSON.stringify(COLLAPSED)); }catch(e){} }
var SORT=loadPref('mm_sort','default');
var SIZE=loadPref('mm_size','large');
var COLLAPSED=loadColl();

function bodyClass(cls,on){ if(on){document.body.classList.add(cls);}else{document.body.classList.remove(cls);} }
function color(st){ if(st==='LIVE')return['#1DB954','#0E1E33']; if(st==='BREAKING')return['#E23B4E','#fff']; if(st==='OFF')return['#2A425C','#8FA6BC']; return['#3A4A5C','#c7d6e5']; }
function showErr(m){ var e=document.getElementById('err'); e.style.display='block'; e.textContent=m; }
function escAttr(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }
function ago(sec){ sec=Math.max(0,Math.round(sec));
  if(sec<60)return sec+'s ago';
  var m=Math.floor(sec/60); if(m<60)return m+'m ago';
  var h=Math.floor(m/60); if(h<24)return h+'h ago';
  return Math.floor(h/24)+'d ago'; }
function srvNow(){ return LAST_UP + (Date.now()/1000 - FETCH_T); }

function applyFocusUI(){
  bodyClass('hasfocus', !!FOCUS_NAME);
  for(var nm in TILES){ if(!TILES.hasOwnProperty(nm))continue;
    if(nm===FOCUS_NAME){TILES[nm].classList.add('focused');}else{TILES[nm].classList.remove('focused');} }
}
function focusTick(){
  if(!FOCUS_NAME) return;
  var f=SNAP_OF[FOCUS_NAME]; if(!f) return;
  var el=TILES[FOCUS_NAME]; if(!el) return;
  var img=el.querySelector('.snapimg');
  if(img){ img.style.visibility=''; img.src='/snap/'+encodeURIComponent(f)+'?t='+Date.now(); }
}
function setFocus(name){
  FOCUS_NAME=(name===FOCUS_NAME)?'':name;
  applyFocusUI(); focusTick();
  var xhr=new XMLHttpRequest();
  xhr.open('GET','/focus?station='+encodeURIComponent(FOCUS_NAME),true);
  try{ xhr.send(); }catch(e){}
}
function openLive(name){ var u=OPEN_URLS[name]; if(u){ try{ window.open(u,'_blank'); }catch(e){} } }

function createTile(name){
  var el=document.createElement('div');
  el.className='tile'; el.setAttribute('data-name',name); el.title='Click to focus / enlarge';
  el.innerHTML='<span class="pinchip">PINNED \u00b7 your station</span>'+
    '<span class="wflag">OFF-SCHEDULE</span>'+
    '<span class="badge"></span>'+
    '<div class="nm"><span class="livedot"></span><span class="nmtext"></span></div>'+
    '<div class="snapwrap"><img class="snapimg" alt=""><div class="playov">\u25b6</div></div>'+
    '<span class="openlive">\u25b6 Open live</span>'+
    '<div class="note"></div>'+
    '<div class="meta"></div>'+
    '<div class="health"></div>';
  el.onclick=function(){ setFocus(name); };
  var ob=el.querySelector('.openlive');
  ob.onclick=function(ev){ if(ev&&ev.stopPropagation)ev.stopPropagation(); openLive(name); };
  var img=el.querySelector('.snapimg');
  img.onerror=function(){ this.style.visibility='hidden'; };
  return el;
}
function updateTile(el,n,s){
  var live=(s.state==='LIVE'||s.state==='BREAKING');
  el.querySelector('.nmtext').textContent=n;
  var b=el.querySelector('.badge'); var c=color(s.state);
  b.textContent=s.state; b.style.background=c[0]; b.style.color=c[1];
  el.classList.toggle('breaking', s.state==='BREAKING');
  el.classList.toggle('islive', live);
  el.classList.toggle('pinned', n===(LAST&&LAST.pinned));
  var conf=/confirming|holding/i.test(s.note||'');
  el.classList.toggle('conf', conf);
  var note=el.querySelector('.note');
  if(conf){ note.innerHTML='<span class="confdot"></span>'+escAttr(s.note||''); }
  else{ note.textContent=s.note||''; }
  note.style.display=(conf||!live)?'block':'none';
  var clickable=live && s.url && s.url.indexOf('VERIFY')<0;
  if(clickable){ OPEN_URLS[n]=s.url; } else { delete OPEN_URLS[n]; }
  el.querySelector('.openlive').style.display=clickable?'inline-block':'none';
  SNAP_OF[n]=s.snap||'';
  var img=el.querySelector('.snapimg');
  if(s.snap){
    el.classList.remove('nosnap');
    var key=s.snap+'@'+(s.snap_epoch||0);
    if(n!==FOCUS_NAME && el._snapkey!==key){
      img.style.visibility=''; img.src='/snap/'+encodeURIComponent(s.snap)+'?t='+(s.snap_epoch||0); el._snapkey=key;
    }
  } else { el.classList.add('nosnap'); }
  el._snapEpoch=s.snap_epoch||0; el._checkedEpoch=s.checked_epoch||0; el._hasSnap=!!s.snap; el._conf=conf;
  el._fails=s.fails||0; el._lastGood=s.last_good_epoch||0; el._hstate=s.state;
  updateMeta(el);
  renderHealth(el);
}
function updateMeta(el){
  if(el._conf) return;
  var m=el.querySelector('.meta'); var ep, label;
  if(el._hasSnap && el._snapEpoch){ ep=el._snapEpoch; label='captured '; }
  else if(el._checkedEpoch){ ep=el._checkedEpoch; label='checked '; }
  else { m.textContent='\u2014'; return; }
  m.textContent=label+ago(srvNow()-ep);
}

function computeItems(){
  var d=LAST, stations=d.stations||{};
  var groupsOrder=(d.groups&&d.groups.length)?d.groups.slice():[];
  var buckets={};
  for(var n in stations){ if(!stations.hasOwnProperty(n))continue; var gg=stations[n].group||''; if(!buckets[gg])buckets[gg]=[]; buckets[gg].push(n); }
  var labels=[];
  for(var i=0;i<groupsOrder.length;i++){ if(buckets[groupsOrder[i]]&&labels.indexOf(groupsOrder[i])<0)labels.push(groupsOrder[i]); }
  for(var bk in buckets){ if(buckets.hasOwnProperty(bk)&&labels.indexOf(bk)<0)labels.push(bk); }
  var showHdr=labels.length>1;
  var rank={BREAKING:0,LIVE:1,OFF:2,UNKNOWN:3};
  var pinned=d.pinned||'';
  var items=[];
  for(var li=0;li<labels.length;li++){ var lab=labels[li]; var names=buckets[lab].slice();
    if(SORT==='status'){
      names.sort(function(a,b){
        if(a===pinned)return -1; if(b===pinned)return 1;
        var ra=rank[stations[a].state]; if(ra===undefined)ra=3;
        var rb=rank[stations[b].state]; if(rb===undefined)rb=3;
        return ra-rb; });
    }
    if(showHdr) items.push({h:lab});
    var col=!!COLLAPSED[lab];
    for(var ni=0;ni<names.length;ni++){ items.push({n:names[ni], hidden:col}); }
  }
  return items;
}
function renderGrid(){
  if(!LAST) return;
  var g=document.getElementById('grid');
  var hs=g.querySelectorAll('.grouphdr'); for(var i=0;i<hs.length;i++){ hs[i].parentNode.removeChild(hs[i]); }
  var items=computeItems(); var seen={};
  for(var j=0;j<items.length;j++){ var it=items[j];
    if(it.h!==undefined){
      var hd=document.createElement('div'); hd.className='grouphdr';
      var col=!!COLLAPSED[it.h];
      hd.textContent=(col?'\u25b8 ':'\u25be ')+it.h;
      (function(lab){ hd.onclick=function(){ COLLAPSED[lab]=!COLLAPSED[lab]; saveColl(); renderGrid(); }; })(it.h);
      g.appendChild(hd);
    } else {
      var el=TILES[it.n]; if(!el){ el=createTile(it.n); TILES[it.n]=el; }
      updateTile(el, it.n, LAST.stations[it.n]);
      el.style.display=it.hidden?'none':'';
      g.appendChild(el); seen[it.n]=1;
    }
  }
  for(var nm in TILES){ if(TILES.hasOwnProperty(nm) && !seen[nm]){ if(TILES[nm].parentNode)TILES[nm].parentNode.removeChild(TILES[nm]); delete TILES[nm]; } }
  applyFocusUI();
}
function counts(d){
  var st=d.stations||{}, nLive=0,nBrk=0,nOff=0,nUnk=0;
  for(var k in st){ if(!st.hasOwnProperty(k))continue; var s=st[k].state;
    if(s==='BREAKING')nBrk++; else if(s==='LIVE')nLive++; else if(s==='OFF')nOff++; else nUnk++; }
  return {live:nLive,brk:nBrk,off:nOff,unk:nUnk};
}
function updateChrome(){
  if(!LAST) return;
  var check=LAST.check_seconds||90;
  var age=Math.max(0,Math.round(srvNow()-LAST_UP));
  var conn=document.getElementById('conn'), dotc='#1DB954', word='connected';
  if(LAST_UP && age>3*check){ dotc='#E23B4E'; word='stale'; }
  else if(LAST_UP && age>1.5*check){ dotc='#F2B441'; word='updating\u2026'; }
  conn.innerHTML='<span class="dot" style="background:'+dotc+'"></span>'+word+' \u00b7 updated '+ago(age);
  var now=new Date(), hh=now.getHours(), ap=hh<12?'AM':'PM', h12=hh%12; if(h12===0)h12=12;
  function p(x){return (x<10?'0':'')+x;}
  var wc=document.getElementById('wclock'); if(wc) wc.textContent=h12+':'+p(now.getMinutes())+':'+p(now.getSeconds())+' '+ap;
  var stale=document.getElementById('stale');
  if(LAST_UP && age>3*check){ stale.style.display='block'; stale.textContent='\u26a0 monitor may be offline \u2014 no update for '+age+'s'; }
  else { stale.style.display='none'; }
  for(var nm in TILES){ if(TILES.hasOwnProperty(nm)){ updateMeta(TILES[nm]); renderHealth(TILES[nm]); } }
}
function render(d){
  LAST=d; LAST_UP=d.updated_epoch||0; FETCH_T=Date.now()/1000;
  document.getElementById('err').style.display='none';
  reschedule(d.check_seconds||90);
  FOCUS_NAME=d.focus||'';
  var c=counts(d);
  var ss=document.getElementById('statusstrip');
  ss.innerHTML='<span class="cpill cp-live">'+c.live+' live</span>'+
    (c.brk?'<span class="cpill cp-brk">'+c.brk+' breaking</span>':'')+
    '<span class="cpill cp-off">'+c.off+' off-air</span>'+
    (c.unk?'<span class="cpill cp-off">'+c.unk+' unknown</span>':'');
  document.getElementById('ws-live').textContent=c.live;
  document.getElementById('ws-brk').textContent=c.brk;
  document.getElementById('ws-off').textContent=c.off;
  renderGrid();
  updateChrome();
}
function tick(){
  var xhr=new XMLHttpRequest();
  xhr.open('GET','market_status.json?_='+Date.now(),true);
  xhr.timeout=8000;
  xhr.onreadystatechange=function(){
    if(xhr.readyState!==4)return;
    if(xhr.status===200){ try{ render(JSON.parse(xhr.responseText)); }catch(e){ showErr('Got data but could not read it: '+e.message); } }
    else{ showErr('Could not load status (HTTP '+xhr.status+'). Is market_monitor.py running?'); }
  };
  xhr.ontimeout=function(){ showErr('Status request timed out \u2014 monitor may be busy or stopped.'); };
  xhr.onerror=function(){ showErr('Cannot reach the monitor at this address.'); };
  try{ xhr.send(); }catch(e){ showErr('Request failed: '+e.message); }
}
var curPoll=0, pollTimer=null;
function reschedule(sec){ sec=sec||90; if(sec===curPoll)return; curPoll=sec;
  if(pollTimer)clearInterval(pollTimer); pollTimer=setInterval(tick,sec*1000);
  var h=document.getElementById('hint'); if(h)h.textContent='auto-refreshes every '+sec+'s'; }
function reqFull(){ var e=document.documentElement, f=e.requestFullscreen||e.webkitRequestFullscreen||e.msRequestFullscreen; if(f){ try{ f.call(e); }catch(_){} } }
function exitFull(){ var f=document.exitFullscreen||document.webkitExitFullscreen||document.msExitFullscreen; if(f&&(document.fullscreenElement||document.webkitFullscreenElement)){ try{ f.call(document); }catch(_){} } }
function setWall(on){ var b=document.getElementById('wall'); bodyClass('wall',on); if(on){reqFull();}else{exitFull();} if(b)b.textContent=on?'Exit wall':'Wall mode'; }
function toggleWall(){ setWall(!document.body.classList.contains('wall')); }
function visibleTileNames(){ var g=document.getElementById('grid'), els=g.getElementsByClassName('tile'), out=[]; for(var i=0;i<els.length;i++){ if(els[i].style.display!=='none') out.push(els[i].getAttribute('data-name')); } return out; }
function applyControls(){
  bodyClass('compact', SIZE==='compact');
  var seg=document.getElementById('sizeseg').getElementsByTagName('span');
  for(var i=0;i<seg.length;i++){ seg[i].className=(seg[i].getAttribute('data-size')===SIZE)?'on':''; }
  document.getElementById('sortbtn').textContent='Sort: '+(SORT==='status'?'status':'default');
}
document.getElementById('reload').onclick=tick;
document.getElementById('wall').onclick=toggleWall;
(function(){ var seg=document.getElementById('sizeseg').getElementsByTagName('span');
  for(var i=0;i<seg.length;i++){ (function(sp){ sp.onclick=function(){ SIZE=sp.getAttribute('data-size'); savePref('mm_size',SIZE); applyControls(); }; })(seg[i]); } })();
document.getElementById('sortbtn').onclick=function(){ SORT=(SORT==='status')?'default':'status'; savePref('mm_sort',SORT); applyControls(); renderGrid(); };
document.addEventListener('keydown',function(e){
  if(e.target && /input|textarea|select/i.test(e.target.tagName||'')) return;
  var k=e.key;
  if(k==='Escape'||e.keyCode===27){ if(FOCUS_NAME){ setFocus(FOCUS_NAME); } else { setWall(false); } return; }
  if(k==='f'||k==='F'){ toggleWall(); return; }
  if(k==='r'||k==='R'){ tick(); return; }
  if(k&&k>='1'&&k<='9'){ var idx=parseInt(k,10)-1, vis=visibleTileNames(); if(idx<vis.length){ setFocus(vis[idx]); } }
});
document.addEventListener('fullscreenchange',function(){ if(!document.fullscreenElement){ bodyClass('wall',false); var b=document.getElementById('wall'); if(b)b.textContent='Wall mode'; } });
applyControls();
tick(); reschedule(90);
setInterval(updateChrome,1000);
setInterval(focusTick,3000);

/* ---- per-tile health line ---- */
function renderHealth(el){
  var h=el.querySelector('.health'); if(!h) return;
  var fails=el._fails||0, lg=el._lastGood||0, stt=el._hstate||'';
  var dot,col,txt;
  if(fails>0 && stt==='UNKNOWN'){ dot='#E23B4E'; col='#F2909A'; txt='feed failing \u00b7 '+fails+' check'+(fails===1?'':'s')+' failed in a row'; }
  else if(fails>0){ dot='#F2B441'; col='#F2B441'; txt=fails+' check'+(fails===1?'':'s')+' failed \u00b7 holding '+stt+(lg?(' \u00b7 last good '+ago(srvNow()-lg)):''); }
  else { dot='#1DB954'; col='#6E869C'; txt='checks OK'+(lg?(' \u00b7 last good '+ago(srvNow()-lg)):''); }
  h.innerHTML='<span class="hdot" style="background:'+dot+'"></span>'+txt; h.style.color=col;
}

/* ---- history + daily rollup (built from /history state-change log) ---- */
var HIST=null, HIST_WINDOW=loadPref('mm_histwin','6h');
function segColor(s){ return s==='LIVE'?'#1DB954':s==='BREAKING'?'#E23B4E':s==='UNKNOWN'?'#3A4A5C':'#2A425C'; }
function fmtHM(sec){ var m=Math.round(sec/60); return Math.floor(m/60)+'h '+('0'+(m%60)).slice(-2)+'m'; }
function clockHM(ep){ var d=new Date(ep*1000),h=d.getHours(),ap=h<12?'a':'p',h12=h%12||12; return h12+':'+('0'+d.getMinutes()).slice(-2)+ap; }
function midnight(){ var d=new Date(); d.setHours(0,0,0,0); return Math.floor(d.getTime()/1000); }
function segClient(name,start,end){
  var h=(HIST&&HIST.stations&&HIST.stations[name])||[], cur='UNKNOWN', i;
  for(i=0;i<h.length;i++){ if(h[i].t<=start)cur=h[i].s; else break; }
  var segs=[],t=start;
  for(i=0;i<h.length;i++){ var e=h[i]; if(e.t<=start||e.t>=end)continue; segs.push({s:cur,a:t,b:e.t}); t=e.t; cur=e.s; }
  segs.push({s:cur,a:t,b:end}); return segs;
}
function statNames(){ return (LAST&&LAST.stations)?Object.keys(LAST.stations):(HIST?Object.keys(HIST.stations):[]); }
function fetchHistory(){
  var x=new XMLHttpRequest(); x.open('GET','/history?_='+Date.now(),true); x.timeout=8000;
  x.onreadystatechange=function(){ if(x.readyState===4 && x.status===200){ try{ HIST=JSON.parse(x.responseText); renderHistory(); renderRollup(); }catch(e){} } };
  try{ x.send(); }catch(e){}
}
function renderHistory(){
  if(!HIST) return;
  var now=HIST.now||Math.floor(Date.now()/1000);
  var start=(HIST_WINDOW==='today')?midnight():(now-6*3600), span=Math.max(1,now-start);
  document.getElementById('histWin').textContent=(HIST_WINDOW==='today')?'today':'last 6h';
  var names=statNames(), html='', i,k;
  for(i=0;i<names.length;i++){ var n=names[i], segs=segClient(n,start,now), live=0, bars='';
    for(k=0;k<segs.length;k++){ var s=segs[k], w=100*(s.b-s.a)/span; if(w<=0)continue;
      if(s.s==='LIVE'||s.s==='BREAKING')live+=(s.b-s.a);
      bars+='<div class="tseg" style="width:'+w.toFixed(3)+'%;background:'+segColor(s.s)+'"></div>'; }
    var cur=(LAST&&LAST.stations[n]&&LAST.stations[n].state)||segs[segs.length-1].s;
    html+='<div class="trow"><div class="tnm"><span class="cdot" style="background:'+segColor(cur)+'"></span>'+n+'</div>'+
      '<div class="tbar">'+bars+'</div><div class="tstat">'+fmtHM(live)+' \u00b7 '+Math.round(100*live/span)+'%</div></div>';
  }
  html+='<div style="display:flex;gap:16px;margin-top:10px;font-size:11.5px;color:#8FA6BC">'+
    '<span><span class="cdot" style="background:#1DB954"></span>live</span>'+
    '<span><span class="cdot" style="background:#E23B4E"></span>breaking</span>'+
    '<span><span class="cdot" style="background:#2A425C"></span>off</span>'+
    '<span><span class="cdot" style="background:#3A4A5C"></span>unknown</span></div>';
  var changes=[];
  for(i=0;i<names.length;i++){ var hh=(HIST.stations[names[i]]||[]);
    for(k=0;k<hh.length;k++){ if(hh[k].t>=start&&hh[k].t<=now) changes.push({n:names[i],t:hh[k].t,s:hh[k].s,prev:(k>0?hh[k-1]:null)}); } }
  changes.sort(function(a,b){return b.t-a.t;});
  html+='<div style="font-size:12px;color:#8FA6BC;letter-spacing:1px;margin:16px 0 2px;font-weight:500">RECENT STATE CHANGES</div>';
  if(!changes.length){ html+='<div style="color:#5E7183;font-size:12.5px;padding:6px 0">No changes in this window.</div>'; }
  for(i=0;i<Math.min(changes.length,10);i++){ var ch=changes[i];
    var label=ch.s==='LIVE'?'came on air':ch.s==='OFF'?'went off-air':ch.s==='BREAKING'?'went BREAKING (off-schedule)':'lost signal (unknown)';
    var col=ch.s==='BREAKING'?'#F2909A':ch.s==='LIVE'?'#7FD79E':ch.s==='UNKNOWN'?'#c7d6e5':'#8FA6BC';
    var dur=ch.prev?(' <span style="color:#5E7183">(was '+ch.prev.s.toLowerCase()+' '+fmtHM(ch.t-ch.prev.t)+')</span>'):'';
    html+='<div class="chg" style="color:'+col+'"><b style="color:#fff;font-weight:500">'+clockHM(ch.t)+'</b> \u2014 '+ch.n+': '+label+dur+'</div>';
  }
  document.getElementById('histBody').innerHTML=html;
  var brk=0; for(i=0;i<changes.length;i++){ if(changes[i].s==='BREAKING')brk++; }
  var hb=document.getElementById('histBrk'); if(brk){ hb.style.display=''; hb.className='pchip brk'; hb.textContent=brk+' breaking'; } else { hb.style.display='none'; }
  document.getElementById('histChg').textContent=changes.length+' changes';
}
function renderRollup(){
  if(!HIST) return;
  var now=HIST.now||Math.floor(Date.now()/1000), start=midnight(), span=Math.max(1,now-start);
  document.getElementById('rollTitle').textContent='Daily rollup \u00b7 '+new Date(start*1000).toLocaleDateString(undefined,{weekday:'short',month:'short',day:'numeric'});
  var names=statNames(), data=[], totalBrk=0, best=null, worst=null, i,k;
  for(i=0;i<names.length;i++){ var n=names[i], segs=segClient(n,start,now), live=0,brk=0,sess=0,firstOn=null,lastOff=null;
    for(k=0;k<segs.length;k++){ var s=segs[k], on=(s.s==='LIVE'||s.s==='BREAKING');
      if(on){ live+=(s.b-s.a); if(firstOn===null)firstOn=s.a; if(k===0||!(segs[k-1].s==='LIVE'||segs[k-1].s==='BREAKING'))sess++; }
      else if(firstOn!==null){ lastOff=s.a; }
      if(s.s==='BREAKING'&&(k===0||segs[k-1].s!=='BREAKING'))brk++;
    }
    totalBrk+=brk; var pct=Math.round(100*live/span);
    data.push({n:n,live:live,pct:pct,sess:sess,brk:brk,firstOn:firstOn,lastOff:lastOff});
    if(best===null||pct>best.pct)best={n:n,pct:pct};
    if(worst===null||pct<worst.pct)worst={n:n,pct:pct};
  }
  var cards='<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:2px 0 10px">'+
    '<div class="mcard"><div class="lab">Breaking events</div><div class="val" style="color:#F2909A">'+totalBrk+'</div></div>'+
    '<div class="mcard"><div class="lab">Most on-air</div><div class="val">'+(best?best.n.split(' ')[0]+' <span style="font-size:13px;color:#7FD79E">'+best.pct+'%</span>':'\u2014')+'</div></div>'+
    '<div class="mcard"><div class="lab">Least on-air</div><div class="val">'+(worst?worst.n.split(' ')[0]+' <span style="font-size:13px;color:#8FA6BC">'+worst.pct+'%</span>':'\u2014')+'</div></div>'+
    '<div class="mcard"><div class="lab">Stations</div><div class="val">'+names.length+'</div></div></div>';
  var rows='<table class="rtab"><tr><th>Station</th><th>Live time</th><th>Uptime</th><th>Sessions</th><th>Breaking</th><th>On-air window</th></tr>';
  for(i=0;i<data.length;i++){ var x=data[i];
    var win=x.firstOn?(clockHM(x.firstOn)+' \u2013 '+((x.lastOff&&x.lastOff>x.firstOn)?clockHM(x.lastOff):'now')):'\u2014';
    rows+='<tr><td class="n">'+x.n+'</td><td>'+fmtHM(x.live)+'</td>'+
      '<td><div style="height:6px;border-radius:3px;background:#0b1626;overflow:hidden;min-width:60px"><div style="height:100%;width:'+x.pct+'%;background:#1DB954"></div></div></td>'+
      '<td>'+x.sess+'</td><td'+(x.brk?' style="color:#F2909A"':'')+'>'+x.brk+'</td><td>'+win+'</td></tr>';
  }
  rows+='</table>';
  var brkList='';
  for(i=0;i<names.length;i++){ var h2=(HIST.stations[names[i]]||[]);
    for(k=0;k<h2.length;k++){ if(h2[k].s==='BREAKING'&&h2[k].t>=start&&h2[k].t<=now){
      var endt=(k+1<h2.length?h2[k+1].t:now), ongoing=(k+1>=h2.length);
      brkList+='<div class="chg" style="color:#d7e3ef"><b style="color:#F2909A;font-weight:500">'+names[i]+'</b> \u00b7 '+clockHM(h2[k].t)+', off-schedule for '+fmtHM(endt-h2[k].t)+(ongoing?' <span style="color:#5E7183">(ongoing)</span>':'')+'</div>'; } } }
  var body=cards+rows;
  if(brkList){ body+='<div style="font-size:12px;color:#8FA6BC;letter-spacing:1px;margin:16px 0 2px;font-weight:500">BREAKING EVENTS TODAY</div>'+brkList; }
  document.getElementById('rollBody').innerHTML=body;
  var rb=document.getElementById('rollBrk'); if(totalBrk){ rb.style.display=''; rb.className='pchip brk'; rb.textContent=totalBrk+' breaking today'; } else { rb.style.display='none'; }
}
function setPanel(bodyId,chevId,openKey,open){
  document.getElementById(bodyId).style.display=open?'block':'none';
  document.getElementById(chevId).textContent=open?'\u25be':'\u25b8';
  savePref(openKey,open?'1':'0');
}
(function(){
  setPanel('histBody','histChev','mm_hist_open', loadPref('mm_hist_open','1')==='1');
  setPanel('rollBody','rollChev','mm_roll_open', loadPref('mm_roll_open','1')==='1');
  document.getElementById('histHead').addEventListener('click',function(e){ if(e.target.id==='histWin')return; setPanel('histBody','histChev','mm_hist_open', document.getElementById('histBody').style.display==='none'); });
  document.getElementById('rollHead').addEventListener('click',function(){ setPanel('rollBody','rollChev','mm_roll_open', document.getElementById('rollBody').style.display==='none'); });
  document.getElementById('histWin').addEventListener('click',function(e){ e.stopPropagation(); HIST_WINDOW=(HIST_WINDOW==='today')?'6h':'today'; savePref('mm_histwin',HIST_WINDOW); renderHistory(); });
})();
fetchHistory(); setInterval(fetchHistory,60000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass

    def do_GET(self):
        if self.path.startswith("/market_status.json"):
            try:
                body = open(STATUS_FILE, "rb").read()
            except Exception:  # noqa: BLE001
                body = b"{}"
            self._send(200, body, "application/json")
        elif self.path.startswith("/snap/"):
            fn = os.path.basename(self.path.split("?", 1)[0])
            fp = os.path.join(SNAP_DIR, fn)
            if fn.endswith(".jpg") and os.path.isfile(fp):
                try:
                    body = open(fp, "rb").read()
                    self._send(200, body, "image/jpeg")
                except Exception:  # noqa: BLE001
                    self._send(404, b"", "text/plain")
            else:
                self._send(404, b"", "text/plain")
        elif self.path.startswith("/focus"):
            try:
                q = parse_qs(urlparse(self.path).query)
                st = q.get("station", [""])[0]
            except Exception:  # noqa: BLE001
                st = ""
            with LOCK:
                STATE["focus"] = st if st in STATIONS else ""
                cur = STATE["focus"]
                write_status()
            self._send(200, json.dumps({"ok": True, "focus": cur}).encode(), "application/json")
        elif self.path.startswith("/history"):
            with LOCK:
                payload = {"now": int(time.time()), "retain_hours": RETAIN_HOURS,
                           "stations": {n: list(HISTORY.get(n, [])) for n in STATIONS}}
            self._send(200, json.dumps(payload).encode(), "application/json")
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, DASH.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._send(404, b"", "text/plain")


def serve():
    logging.info("Dashboard on http://<this-pc>:%d/", SERVER_PORT)
    ThreadingHTTPServer(("0.0.0.0", SERVER_PORT), H).serve_forever()


def capture_loop():
    """The monitor's work loop (capture + evaluate + rollup), with crash-restart.
    Runs forever. Used by main() and by the unified WLWT site (which runs its own
    single HTTP server, so it calls this instead of main())."""
    while True:
        try:
            with make_capture() as cap:
                while True:
                    for name in STATIONS:
                        live, note = cap.check(name)
                        if live is not None:            # positioned on it -> grab a thumbnail
                            cap.snapshot(name)
                        with LOCK:
                            evaluate(name, live, note); write_status()
                        logging.info("%s: %s (%s)", name, STATE["stations"][name]["state"], note)
                    maybe_daily_rollup()
                    focus_wait(cap)
        except KeyboardInterrupt:
            break
        except Exception as exc:  # noqa: BLE001
            logging.exception("crashed: %s — restart 15s", exc); time.sleep(15)


def start_engine(serve_http=True):
    """Start history + capture. If serve_http, also start the monitor's own
    standalone dashboard server (used when running market_monitor.py directly)."""
    logging.info("Market Monitor starting (%s capture).", CAPTURE_MODE)
    load_history()
    if serve_http:
        threading.Thread(target=serve, daemon=True).start()
    with LOCK:
        add_event("Monitor", "started \u00b7 watching %d stations" % len(STATIONS))
    write_status()


def main():
    start_engine(serve_http=True)
    capture_loop()


def run_check():
    """One capture pass over every station, print a table, exit. No server, no
    loop. A commissioning / pre-flight tool: confirms each source loads and reads
    LIVE/OFF and that a snapshot can be grabbed, before trusting it on the wall.
    Returns non-zero if any station failed to load/grab."""
    print("Market Monitor - capture self-test (%s mode)\n" % CAPTURE_MODE)
    try:
        cap = make_capture()
    except Exception as exc:  # noqa: BLE001
        print("Could not start the %s capture backend:\n  %s" % (CAPTURE_MODE, exc))
        return 2
    live_n = notlive_n = failed_n = 0
    try:
        for name in STATIONS:
            try:
                live, note = cap.check(name)
                snapped = cap.snapshot(name) if live is not None else False
            except Exception as exc:  # noqa: BLE001
                live, note, snapped = None, "error: %s" % type(exc).__name__, False
            if live is True:
                res = "LIVE (signal)"; live_n += 1
            elif live is False:
                res = "not live"; notlive_n += 1
            else:
                res = "NO SIGNAL/fail"; failed_n += 1
            print("  %-22s %-15s snap:%-4s %s" % (name, res, "yes" if snapped else "no", note))
    finally:
        cap.close()
    print("\n%d live  %d not-live  %d failed  (of %d stations)" %
          (live_n, notlive_n, failed_n, len(STATIONS)))
    if failed_n:
        print("\nWARNING: %d station(s) failed to load/grab. Check those URLs/feeds "
              "before relying on the wall." % failed_n)
    return 1 if failed_n else 0


if __name__ == "__main__":
    if "--check" in sys.argv or "-c" in sys.argv:
        raise SystemExit(run_check())
    main()
