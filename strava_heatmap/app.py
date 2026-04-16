#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Strava runs heatmap web app.

A tiny single-file web app that renders a GitHub-style heatmap of Strava
running activities read from a sqlite database. The database is assumed to
follow the schema in ~/git/wiki/activities/schema.sql and is updated
independently from this app — each request re-queries the DB.

Usage:
    uv run app.py                              # serve on :8765, default DB
    uv run app.py --db /path/to/strava.db
    uv run app.py --port 9000
    STRAVA_DB=/path/to/strava.db uv run app.py
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sqlite3
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_DB = Path.home() / "git" / "wiki" / "activities" / "strava.db"
RUN_TYPES = ("Run", "TrailRun", "VirtualRun")

# Strava orange ramp. Level 0 is the empty/neutral cell; 1..4 build up to the
# Strava brand orange (#FC4C02).
COLOURS = ["#ebedf0", "#fdd9c7", "#fb9e74", "#fc6d26", "#fc4c02"]


def load_runs(db_path: Path, start: date, end: date) -> dict[str, dict]:
    """Return {iso_date: {distance_km, moving_time_s, count}} for the range."""
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        placeholders = ",".join("?" * len(RUN_TYPES))
        sql = f"""
            SELECT DATE(start_date_local) AS day,
                   SUM(distance) / 1000.0  AS km,
                   SUM(moving_time)        AS secs,
                   COUNT(*)                AS runs
            FROM strava_activities
            WHERE DATE(start_date_local) BETWEEN ? AND ?
              AND sport_type IN ({placeholders})
            GROUP BY day
        """
        cur.execute(sql, [start.isoformat(), end.isoformat(), *RUN_TYPES])
        return {
            row[0]: {"km": row[1] or 0.0, "secs": row[2] or 0, "runs": row[3] or 0}
            for row in cur.fetchall()
        }
    finally:
        conn.close()


def build_weeks(start: date, end: date) -> list[list[date | None]]:
    """
    Build weeks as columns of 7 days (Sun..Sat, to match GitHub's layout).
    Out-of-range days are None.
    """
    # Align to the Sunday on/before `start`.
    # Python weekday(): Mon=0..Sun=6. We want Sun=0.
    def sun_index(d: date) -> int:
        return (d.weekday() + 1) % 7

    week_start = start - timedelta(days=sun_index(start))
    weeks: list[list[date | None]] = []
    cursor = week_start
    while cursor <= end:
        week: list[date | None] = []
        for dow in range(7):
            d = cursor + timedelta(days=dow)
            week.append(d if start <= d <= end else None)
        weeks.append(week)
        cursor += timedelta(days=7)
    return weeks


def level_for(km: float, max_km: float) -> int:
    if km <= 0 or max_km <= 0:
        return 0
    ratio = km / max_km
    # matches the terminal heatmap's thresholds
    if ratio >= 0.8:
        return 4
    if ratio >= 0.6:
        return 3
    if ratio >= 0.4:
        return 2
    if ratio >= 0.2:
        return 1
    return 1  # anything > 0 gets at least level 1


def db_mtime(db_path: Path) -> float:
    """Return the DB file's modification time as a float, or 0.0 if missing."""
    try:
        return db_path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def render_html(db_path: Path, start: date, end: date) -> str:
    mtime = db_mtime(db_path)
    data = load_runs(db_path, start, end)
    weeks = build_weeks(start, end)
    max_km = max((v["km"] for v in data.values()), default=0.0)

    # Month labels: emit a label above the first week of each new month.
    month_labels: list[tuple[int, str]] = []  # (column_index, label)
    prev_month = None
    for col, week in enumerate(weeks):
        ref = next((d for d in week if d is not None), None)
        if ref and ref.month != prev_month:
            prev_month = ref.month
            month_labels.append((col, ref.strftime("%b")))

    # Build cell grid: rows = 7 (Sun..Sat), cols = len(weeks)
    cells_svg: list[str] = []
    CELL = 12     # cell size in px
    GAP = 3       # gap between cells
    LEFT = 30     # left margin for day labels
    TOP = 20      # top margin for month labels

    for col, week in enumerate(weeks):
        for dow, d in enumerate(week):
            x = LEFT + col * (CELL + GAP)
            y = TOP + dow * (CELL + GAP)
            if d is None:
                # render an invisible spacer so the layout stays aligned
                continue
            iso = d.isoformat()
            entry = data.get(iso)
            if entry:
                km = entry["km"]
                runs = entry["runs"]
                level = level_for(km, max_km)
                tip_runs = f"{runs} run{'s' if runs != 1 else ''}"
                tooltip = f"{iso} · {km:.2f} km · {tip_runs}"
            else:
                level = 0
                tooltip = f"{iso} · no run"
            fill = COLOURS[level]
            cells_svg.append(
                f'<rect x="{x}" y="{y}" width="{CELL}" height="{CELL}" rx="2" ry="2" '
                f'fill="{fill}" data-tip="{html.escape(tooltip, quote=True)}"/>'
            )

    # Month label text
    for col, label in month_labels:
        x = LEFT + col * (CELL + GAP)
        cells_svg.append(
            f'<text x="{x}" y="{TOP - 6}" class="lbl">{html.escape(label)}</text>'
        )

    # Day-of-week labels (show Mon, Wed, Fri)
    dow_names = {1: "Mon", 3: "Wed", 5: "Fri"}
    for dow, name in dow_names.items():
        y = TOP + dow * (CELL + GAP) + CELL - 2
        cells_svg.append(f'<text x="0" y="{y}" class="lbl">{name}</text>')

    width = LEFT + len(weeks) * (CELL + GAP) + 10
    height = TOP + 7 * (CELL + GAP) + 30  # extra space for legend

    # Legend (bottom-right)
    legend_x = width - (len(COLOURS) * (CELL + GAP)) - 60
    legend_y = TOP + 7 * (CELL + GAP) + 14
    cells_svg.append(
        f'<text x="{legend_x - 32}" y="{legend_y + 10}" class="lbl">Less</text>'
    )
    for i, c in enumerate(COLOURS):
        lx = legend_x + i * (CELL + GAP)
        cells_svg.append(
            f'<rect x="{lx}" y="{legend_y}" width="{CELL}" height="{CELL}" rx="2" ry="2" fill="{c}"/>'
        )
    more_x = legend_x + len(COLOURS) * (CELL + GAP) + 4
    cells_svg.append(f'<text x="{more_x}" y="{legend_y + 10}" class="lbl">More</text>')

    # Summary stats
    total_km = sum(v["km"] for v in data.values())
    active_days = len(data)

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">\n'
        + "\n".join(cells_svg)
        + "\n</svg>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Strava Runs Heatmap</title>
<style>
  :root {{
    --bg: #fafafa;
    --fg: #24292f;
    --muted: #656d76;
    --strava: #fc4c02;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 32px 24px;
    background: var(--bg);
    color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  }}
  .wrap {{
    max-width: max-content;
    margin: 0 auto;
  }}
  h1 {{
    margin: 0 0 4px 0;
    font-size: 18px;
    font-weight: 600;
  }}
  h1 .dot {{ color: var(--strava); }}
  .meta {{
    color: var(--muted);
    font-size: 13px;
    margin-bottom: 20px;
  }}
  .card {{
    background: #fff;
    border: 1px solid #d0d7de;
    border-radius: 8px;
    padding: 16px 20px;
    overflow-x: auto;
  }}
  svg text.lbl {{
    font: 10px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    fill: var(--muted);
  }}
  svg rect {{ shape-rendering: geometricPrecision; }}
  svg rect:hover {{ stroke: #1f2328; stroke-width: 1; }}
  #tt {{
    position: fixed;
    pointer-events: none;
    background: #24292f;
    color: #fff;
    font: 12px -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    padding: 5px 8px;
    border-radius: 6px;
    white-space: nowrap;
    transform: translate(-50%, calc(-100% - 8px));
    opacity: 0;
    transition: opacity 80ms ease-out;
    z-index: 10;
  }}
  #tt.show {{ opacity: 1; }}
</style>
</head>
<body>
  <div class="wrap">
    <h1><span class="dot">●</span> Strava runs heatmap</h1>
    <div class="meta">
      {start.isoformat()} → {end.isoformat()}
      &nbsp;·&nbsp; {active_days} active days
      &nbsp;·&nbsp; {total_km:.1f} km total
      &nbsp;·&nbsp; max day {max_km:.1f} km
    </div>
    <div class="card">
      {svg}
    </div>
  </div>
  <div id="tt" role="tooltip"></div>
  <script>
    // --- tooltip ---
    (function () {{
      const tt = document.getElementById('tt');
      document.querySelectorAll('svg rect[data-tip]').forEach(function (r) {{
        r.addEventListener('mouseenter', function (e) {{
          tt.textContent = r.getAttribute('data-tip');
          const box = r.getBoundingClientRect();
          tt.style.left = (box.left + box.width / 2) + 'px';
          tt.style.top = box.top + 'px';
          tt.classList.add('show');
        }});
        r.addEventListener('mouseleave', function () {{
          tt.classList.remove('show');
        }});
      }});
    }})();

    // --- live update: poll DB mtime and reload on change ---
    (function () {{
      const INITIAL_MTIME = {mtime!r};
      const POLL_MS = 10000;
      async function check() {{
        try {{
          const r = await fetch('/mtime', {{ cache: 'no-store' }});
          if (!r.ok) return;
          const j = await r.json();
          if (j.mtime && j.mtime !== INITIAL_MTIME) {{
            location.reload();
          }}
        }} catch (e) {{ /* ignore, try again next tick */ }}
      }}
      setInterval(check, POLL_MS);
    }})();
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    db_path: Path = DEFAULT_DB  # set in main()

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.rstrip("/") or "/"
        if path == "/":
            try:
                today = date.today()
                # last 53 weeks, aligned so today is visible
                start = today - timedelta(weeks=52)
                body = render_html(self.db_path, start, today).encode("utf-8")
            except sqlite3.Error as e:
                self.send_error(500, f"sqlite error: {e}")
                return
            except FileNotFoundError:
                self.send_error(
                    500,
                    f"database not found at {self.db_path}. "
                    "Pass --db or set STRAVA_DB.",
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/mtime":
            self._send_json({"mtime": db_mtime(self.db_path)})
            return
        self.send_error(404)


def main() -> None:
    parser = argparse.ArgumentParser(description="Strava runs heatmap web app")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.environ.get("STRAVA_DB", str(DEFAULT_DB))),
        help=f"Path to strava.db (default: {DEFAULT_DB})",
    )
    parser.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    parser.add_argument("--host", default="127.0.0.1", help="Host (default: 127.0.0.1)")
    args = parser.parse_args()

    if not args.db.exists():
        raise SystemExit(f"error: db not found at {args.db}")

    Handler.db_path = args.db
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"strava_heatmap: serving http://{args.host}:{args.port}  (db={args.db})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
