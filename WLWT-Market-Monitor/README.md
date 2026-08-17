# WLWT Newsroom Tools

An internal newsroom dashboard for WLWT — three tools on one small Python web
app, one process, one port (`8090`). Anyone on the station LAN can open it in a
browser; no accounts to manage.

## What's inside

- **Channel 5 Market Monitor** (`/monitor`) — a live "who's on air / who's
  breaking" board for competitor and regional stations. Status tiles, wall mode,
  station history, and a daily rollup. A site-wide **breaking badge** lights up
  on every page the moment a competitor goes live off-schedule.
- **Post-Show Report** (`/reports`) — crew log a quick per-shift report (ran
  clean, or issues with category, system, severity, and whether it reached air).
  The **Trends** page shows recent reports, recurring "repeat problem" flags, and
  the numbers behind them; click any system to see its full history.
- **Maintenance** (`/maintenance`) — recurring engineering tasks (daily / weekly
  / monthly). A **Due** view shows what's overdue, due today, and this week (with
  a "Done today" section and progress), a rule-driven **Calendar** shows the
  month at a glance, and every task has an **audit history** of when it was last
  serviced and by whom.

A **Settings** page (gear icon) edits the station list, shift/show and category
lists, systems, maintenance areas, alert recipients, and backups — all stored in
`config.json`. Settings is protected by a light passcode (default **`1111`** —
change it once you're in).

## Requirements

- **Python 3.9+**
- **Playwright + Chromium** (used by the Market Monitor to check competitor sites)

## Clone

```bash
git clone https://github.com/YOUR-USERNAME/wlwt-newsroom-tools.git
cd wlwt-newsroom-tools
```

(Replace `YOUR-USERNAME/wlwt-newsroom-tools` with your repo's path. If your repo
puts the code inside a `WLWT-Market-Monitor/` subfolder, `cd` into that.)

## Install

Install the one external dependency and its browser:

```bash
# Windows
py -m pip install playwright
py -m playwright install chromium

# macOS / Linux
python3 -m pip install playwright
python3 -m playwright install chromium
```

Everything else uses the Python standard library (no other packages needed).

## Run

```bash
# Windows
py wlwt_site.py
#   ...or just double-click run.bat

# macOS / Linux
python3 wlwt_site.py
```

You'll see `WLWT Newsroom Tools on http://localhost:8090/`. Open that address in
a browser. Leave the window open while it runs; press **Ctrl+C** to stop.

The Market Monitor engine runs inside this one process. You can still run the
monitor by itself with `py market_monitor.py`, and `py market_monitor.py --check`
does a one-pass self-test.

### Open it from other newsroom PCs

On the host PC find its IP (`ipconfig` on Windows), then others browse to
`http://THAT-IP:8090/`. IT may need to allow inbound TCP port **8090** through
the host's Windows Firewall.

## First run

On first launch the app creates, in the project folder:

- `reports.db` and `maintenance.db` — the SQLite databases (your data)
- `config.json` — settings, seeded from the built-in defaults
- `backups/` — nightly copies of `reports.db`
- `snapshots/` — competitor screenshots for the monitor

None of these are tracked by Git (see `.gitignore`). **Change the default
Settings passcode (`1111`)** before real use: open Settings, unlock with `1111`,
then use the "Change or remove passcode" control at the bottom.

## Updating an existing install

From the project folder:

```bash
git pull
```

Your `config.json` and databases are left untouched (they're git-ignored), so
your data and settings survive updates.

## Project layout

| File | What it is |
|------|------------|
| `wlwt_site.py` | The web app: routing, Post-Show Report, Maintenance, Settings |
| `market_monitor.py` | The Market Monitor engine + dashboard |
| `reports_db.py` | Post-Show Report database layer (SQLite) |
| `maintenance_db.py` | Maintenance tasks + completions (SQLite) |
| `config_store.py` | Reads/writes `config.json` |
| `run.bat` | Windows double-click launcher |
| `INSTALL.txt` | Plain-text setup notes |

## Notes

- It's a trusted-LAN internal tool: the Settings passcode is a light deterrent,
  not full authentication, and the app has no user accounts.
- Email/Teams/Slack alerting is optional and off by default; recipients are set
  in Settings, but actual email sending requires SMTP configured in
  `market_monitor.py`.
