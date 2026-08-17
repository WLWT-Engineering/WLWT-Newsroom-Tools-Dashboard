"""
Post-Show Report data layer (SQLite, standard library only).

A submission is one shift-block check-in (a row in `shifts`). If the shift had
issues, each issue is a row in `reports` linked to that shift. Clean shifts have
no reports and serve as the baseline that repeat-flags are measured against.

Everything the dashboard/flags/trends show is derived from these two tables.
"""

import os
import time
import sqlite3
from datetime import datetime

DB_PATH = "reports.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at INTEGER NOT NULL,
  date TEXT NOT NULL,
  shift TEXT NOT NULL,
  position TEXT,
  reporter TEXT,
  outcome TEXT NOT NULL              -- 'clean' | 'issues'
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shift_id INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  date TEXT NOT NULL,
  shift TEXT,
  show TEXT,
  position TEXT,
  reporter TEXT,
  category TEXT,
  system TEXT,
  severity TEXT,
  reached_air INTEGER DEFAULT 0,     -- 0/1
  description TEXT,
  status TEXT NOT NULL DEFAULT 'open',  -- 'open' | 'investigating' | 'resolved'
  root_cause TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_reports_catsys ON reports(category, system);
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at);
"""


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL;")   # better concurrency for LAN multi-user
    return con


def init_db():
    con = connect()
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


def add_submission(sub):
    """sub = {date, shift, position, reporter, outcome, issues:[{show,category,
    system,severity,reached_air,description}, ...]}. Returns the new shift id."""
    now = int(time.time())
    con = connect()
    try:
        cur = con.execute(
            "INSERT INTO shifts(created_at,date,shift,position,reporter,outcome) VALUES(?,?,?,?,?,?)",
            (now, sub["date"], sub["shift"], sub.get("position", ""),
             sub.get("reporter", ""), sub["outcome"]))
        shift_id = cur.lastrowid
        if sub["outcome"] == "issues":
            for it in sub.get("issues", []):
                con.execute(
                    """INSERT INTO reports(shift_id,created_at,updated_at,date,shift,show,position,
                       reporter,category,system,severity,reached_air,description,status,root_cause)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?, 'open','')""",
                    (shift_id, now, now, sub["date"], sub["shift"], it.get("show", ""),
                     sub.get("position", ""), sub.get("reporter", ""),
                     it.get("category", ""), it.get("system", ""), it.get("severity", ""),
                     1 if it.get("reached_air") else 0, it.get("description", "")))
        con.commit()
        return shift_id
    finally:
        con.close()


def get_report(rid):
    con = connect()
    try:
        r = con.execute("SELECT * FROM reports WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def update_report(rid, status=None, root_cause=None):
    con = connect()
    try:
        cur = get_report(rid)
        if not cur:
            return False
        con.execute("UPDATE reports SET status=?, root_cause=?, updated_at=? WHERE id=?",
                    (status or cur["status"],
                     root_cause if root_cause is not None else cur["root_cause"],
                     int(time.time()), rid))
        con.commit()
        return True
    finally:
        con.close()


def recent(limit=40):
    """Unified recent list for the dashboard: clean shifts + individual reports,
    newest first. Each item has a 'kind' of 'clean' or 'report'."""
    con = connect()
    try:
        items = []
        for r in con.execute("SELECT * FROM reports ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)):
            d = dict(r); d["kind"] = "report"; items.append(d)
        for s in con.execute("SELECT * FROM shifts WHERE outcome='clean' ORDER BY created_at DESC LIMIT ?", (limit,)):
            d = dict(s); d["kind"] = "clean"; items.append(d)
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return items[:limit]
    finally:
        con.close()


def flags(threshold=3, days=30):
    """Repeat problems: same (category, system) logged >= threshold times in the
    window. Returns list sorted by count desc with fill % relative to the top."""
    since = int(time.time()) - days * 86400
    con = connect()
    try:
        rows = con.execute(
            """SELECT category, system, COUNT(*) n,
                      SUM(reached_air) air, MAX(date) last_seen
               FROM reports WHERE created_at >= ?
               GROUP BY category, system HAVING n >= ?
               ORDER BY n DESC, last_seen DESC""",
            (since, threshold)).fetchall()
        out = [dict(r) for r in rows]
        top = max([r["n"] for r in out], default=1)
        for r in out:
            r["fill"] = round(100.0 * r["n"] / top)
        return out
    finally:
        con.close()


def counts(days=30):
    since = int(time.time()) - days * 86400
    con = connect()
    try:
        c = {"open": 0, "investigating": 0, "resolved": 0, "clean_shifts": 0}
        for r in con.execute("SELECT status, COUNT(*) n FROM reports GROUP BY status"):
            if r["status"] in c:
                c[r["status"]] = r["n"]
        c["clean_shifts"] = con.execute(
            "SELECT COUNT(*) n FROM shifts WHERE outcome='clean' AND created_at >= ?",
            (since,)).fetchone()["n"]
        return c
    finally:
        con.close()


def trends(days=30):
    """Aggregates for the Trends page (Stage 2 uses this)."""
    since = int(time.time()) - days * 86400
    con = connect()
    try:
        total = con.execute("SELECT COUNT(*) n, SUM(reached_air) air FROM reports WHERE created_at>=?",
                            (since,)).fetchone()
        by_cat = [dict(r) for r in con.execute(
            "SELECT category, COUNT(*) n FROM reports WHERE created_at>=? GROUP BY category ORDER BY n DESC",
            (since,))]
        by_sys = [dict(r) for r in con.execute(
            "SELECT category, system, COUNT(*) n FROM reports WHERE created_at>=? GROUP BY category,system ORDER BY n DESC LIMIT 6",
            (since,))]
        by_shift = [dict(r) for r in con.execute(
            "SELECT shift, COUNT(*) n FROM reports WHERE created_at>=? GROUP BY shift",
            (since,))]
        return {"total": total["n"] or 0, "air": total["air"] or 0,
                "by_cat": by_cat, "by_sys": by_sys, "by_shift": by_shift}
    finally:
        con.close()


def per_week(weeks=5):
    """Issue counts (and reached-air portion) for each of the last `weeks` weeks,
    oldest -> newest, each with a short label."""
    now = int(time.time()) + 1   # +1 so items created this second land in the newest bucket
    out = []
    con = connect()
    try:
        for i in range(weeks - 1, -1, -1):
            end = now - i * 7 * 86400
            start = end - 7 * 86400
            r = con.execute(
                "SELECT COUNT(*) n, SUM(reached_air) air FROM reports WHERE created_at>=? AND created_at<?",
                (start, end)).fetchone()
            out.append({"label": datetime.fromtimestamp(start).strftime("%b %d"),
                        "n": r["n"] or 0, "air": r["air"] or 0})
        return out
    finally:
        con.close()


def median_fix_days(days=30):
    """Median days from created to resolved among resolved reports in the window.
    Returns None if there are no resolved reports yet."""
    since = int(time.time()) - days * 86400
    con = connect()
    try:
        rows = con.execute(
            "SELECT (updated_at-created_at) d FROM reports WHERE status='resolved' AND updated_at>=?",
            (since,)).fetchall()
        vals = sorted(max(0, r["d"]) for r in rows)
        if not vals:
            return None
        m = len(vals) // 2
        mid = vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2.0
        return round(mid / 86400.0, 1)
    finally:
        con.close()


def reports_for_system(category, system):
    """Every report for one category+system, newest first (all-time)."""
    con = connect()
    try:
        rows = con.execute(
            "SELECT * FROM reports WHERE category=? AND system=? ORDER BY created_at DESC, id DESC",
            (category, system)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def backup(dirpath="backups"):
    """Copy the DB to a dated file using SQLite's online backup API (safe while
    the app is running)."""
    if not os.path.exists(DB_PATH):
        return None
    os.makedirs(dirpath, exist_ok=True)
    dst = os.path.join(dirpath, "reports-%s.db" % datetime.now().strftime("%Y%m%d"))
    src = connect()
    try:
        dstcon = sqlite3.connect(dst)
        try:
            src.backup(dstcon)
        finally:
            dstcon.close()
        return dst
    finally:
        src.close()
