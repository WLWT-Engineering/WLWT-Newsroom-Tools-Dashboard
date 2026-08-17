"""
Maintenance / engineering tasks (SQLite, standard library only).

Tasks carry a recurrence *rule* — the calendar is generated from the rule, not
stored per-month, so every future month is already populated. Nothing is copied
forward; editing a task updates all months at once.

Recurrence strings:
  "daily"
  "weekly:Mon,Fri"       (comma-separated weekday abbreviations Mon..Sun)
  "monthly:7"            (day of month; clamped to the last day for short months)

"Due" is computed from the rule + the last logged completion:
  - the most recent scheduled occurrence on/before today is the current due date
  - if a completion was logged on/after that date, the task is done and its next
    due date is the next future occurrence
  - otherwise it's due today (occurrence == today) or overdue (occurrence < today)
This gives a single current due per task — overdue shows once, it doesn't pile up.
"""

import time
import sqlite3
import calendar
from datetime import date, datetime, timedelta

DB_PATH = "maintenance.db"
WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at INTEGER NOT NULL,
  name TEXT NOT NULL,
  area TEXT,
  assignee TEXT,
  recurrence TEXT NOT NULL,          -- daily | weekly:Mon,Fri | monthly:7
  start_date TEXT NOT NULL,          -- YYYY-MM-DD
  priority TEXT DEFAULT 'normal',    -- low | normal | high
  notes TEXT DEFAULT '',
  active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS completions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  done_at INTEGER NOT NULL,
  done_date TEXT NOT NULL,           -- YYYY-MM-DD
  who TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_comp_task ON completions(task_id);
"""


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL;")
    return con


def init_db():
    con = connect()
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


# ------------------------------- CRUD --------------------------------------
def add_task(t):
    con = connect()
    try:
        cur = con.execute(
            "INSERT INTO tasks(created_at,name,area,assignee,recurrence,start_date,priority,notes,active)"
            " VALUES(?,?,?,?,?,?,?,?,1)",
            (int(time.time()), t["name"], t.get("area", ""), t.get("assignee", ""),
             t["recurrence"], t["start_date"], t.get("priority", "normal"), t.get("notes", "")))
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def get_task(tid):
    con = connect()
    try:
        r = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def update_task(tid, fields):
    cur = get_task(tid)
    if not cur:
        return False
    allowed = ("name", "area", "assignee", "recurrence", "start_date", "priority", "notes", "active")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            sets.append("%s=?" % k)
            vals.append(fields[k])
    if not sets:
        return False
    vals.append(tid)
    con = connect()
    try:
        con.execute("UPDATE tasks SET %s WHERE id=?" % ",".join(sets), vals)
        con.commit()
        return True
    finally:
        con.close()


def list_tasks(active_only=True):
    con = connect()
    try:
        q = "SELECT * FROM tasks"
        if active_only:
            q += " WHERE active=1"
        q += " ORDER BY name COLLATE NOCASE"
        return [dict(r) for r in con.execute(q)]
    finally:
        con.close()


def add_completion(task_id, who="", on_date=None):
    dd = on_date or date.today().isoformat()
    try:
        date.fromisoformat(dd)
    except (ValueError, TypeError):
        dd = date.today().isoformat()
    con = connect()
    try:
        con.execute("INSERT INTO completions(task_id,done_at,done_date,who) VALUES(?,?,?,?)",
                    (task_id, int(time.time()), dd, who))
        con.commit()
    finally:
        con.close()


def last_completion_date(task_id):
    con = connect()
    try:
        r = con.execute("SELECT MAX(done_date) d FROM completions WHERE task_id=?", (task_id,)).fetchone()
        return date.fromisoformat(r["d"]) if r and r["d"] else None
    finally:
        con.close()


def completions_for(task_id, limit=20):
    con = connect()
    try:
        return [dict(r) for r in con.execute(
            "SELECT * FROM completions WHERE task_id=? ORDER BY done_at DESC LIMIT ?", (task_id, limit))]
    finally:
        con.close()


def todays_completion(task_id):
    """The most recent completion logged with today's date, or None."""
    con = connect()
    try:
        r = con.execute(
            "SELECT * FROM completions WHERE task_id=? AND done_date=? ORDER BY done_at DESC LIMIT 1",
            (task_id, date.today().isoformat())).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def delete_todays_completions(task_id):
    con = connect()
    try:
        con.execute("DELETE FROM completions WHERE task_id=? AND done_date=?",
                    (task_id, date.today().isoformat()))
        con.commit()
    finally:
        con.close()


# --------------------------- recurrence logic ------------------------------
def occurs_on(recurrence, start, d):
    """Does this rule land on date d (a datetime.date), given a start date?"""
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if d < start:
        return False
    kind, _, param = (recurrence or "").partition(":")
    if kind == "daily":
        return True
    if kind == "weekly":
        days = [x.strip() for x in param.split(",") if x.strip()]
        return WEEK[d.weekday()] in days
    if kind == "monthly":
        try:
            day = int(param)
        except ValueError:
            day = 1
        last = calendar.monthrange(d.year, d.month)[1]
        return d.day == min(day, last)
    return False


def _occ_on_or_before(rec, start, d, limit=800):
    for i in range(limit):
        cand = d - timedelta(days=i)
        if cand < start:
            return None
        if occurs_on(rec, start, cand):
            return cand
    return None


def _occ_on_or_after(rec, start, d, limit=800):
    base = max(d, start)
    for i in range(limit):
        cand = base + timedelta(days=i)
        if occurs_on(rec, start, cand):
            return cand
    return None


def task_status(task, today=None):
    """Return {effective_due, state, days_late, last_done} for one task.
    state is 'overdue' | 'today' | 'upcoming'."""
    today = today or date.today()
    rec = task["recurrence"]
    start = date.fromisoformat(task["start_date"])
    last_done = last_completion_date(task["id"])
    prev = _occ_on_or_before(rec, start, today)
    if prev is None:                                   # hasn't started yet
        nxt = _occ_on_or_after(rec, start, today)
        return {"effective_due": nxt, "state": "upcoming", "days_late": 0, "last_done": last_done}
    if last_done and last_done >= prev:                # this occurrence already done
        nxt = _occ_on_or_after(rec, start, today + timedelta(days=1))
        return {"effective_due": nxt, "state": "upcoming", "days_late": 0, "last_done": last_done}
    days = (today - prev).days                         # currently due
    return {"effective_due": prev, "state": "overdue" if prev < today else "today",
            "days_late": days, "last_done": last_done}


def all_status(today=None, active_only=True):
    today = today or date.today()
    return [(t, task_status(t, today)) for t in list_tasks(active_only=active_only)]


def month_occurrences(year, month, active_only=True):
    """For a calendar month, map day-number -> list of tasks occurring that day."""
    last = calendar.monthrange(year, month)[1]
    tasks = list_tasks(active_only=active_only)
    out = {d: [] for d in range(1, last + 1)}
    for t in tasks:
        start = date.fromisoformat(t["start_date"])
        rec = t["recurrence"]
        for d in range(1, last + 1):
            if occurs_on(rec, start, date(year, month, d)):
                out[d].append(t)
    return out


def describe(recurrence):
    kind, _, param = (recurrence or "").partition(":")
    if kind == "daily":
        return "every day"
    if kind == "weekly":
        days = [x.strip() for x in param.split(",") if x.strip()]
        if len(days) == 7:
            return "every day"
        return "every " + ", ".join(days)
    if kind == "monthly":
        try:
            n = int(param)
        except ValueError:
            n = 1
        suf = "th" if 11 <= n <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return "monthly on the %d%s" % (n, suf)
    return recurrence or ""
