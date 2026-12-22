import html
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from app.retry import MAX_SYNC_FAILURES
from app.stations import journey_station_evas


def render_dashboard(db_path: str, csrf_token: str = "") -> str:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        imported = conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
        failures = conn.execute(
            """
            SELECT user_name, journey_id, attempts, last_failed_at, stage, error,
                   origin, destination, operator_name, operator_id, diagnostics,
                   attempts_since_reset, retry_not_before, refresh_stations_requested
            FROM import_failures ORDER BY last_failed_at DESC
            """
        ).fetchall()
        rate_limit = conn.execute(
            "SELECT retry_not_before FROM traewelling_rate_limit WHERE id = 1"
        ).fetchone()

    def text(value: object) -> str:
        return html.escape(str(value) if value else "–")

    def json_tree(value: object, label: str = "", root: bool = False) -> str:
        prefix = f'<span class="json-key">{html.escape(label)}: </span>' if label else ""
        if isinstance(value, dict):
            entries = [(json.dumps(key, ensure_ascii=False), item) for key, item in value.items()]
            kind = "{...}"
        elif isinstance(value, list):
            entries = [(f"[{index}]", item) for index, item in enumerate(value)]
            kind = "[...]"
        else:
            return f'<div class="json-leaf">{prefix}{html.escape(json.dumps(value, ensure_ascii=False))}</div>'

        if not entries:
            empty = "{}" if isinstance(value, dict) else "[]"
            return f'<div class="json-leaf">{prefix}{empty}</div>'
        children = "".join(json_tree(item, key) for key, item in entries)
        opened = " open" if root else ""
        return (
            f'<details class="json-node"{opened}><summary>{prefix}{kind} '
            f'<span class="muted">({len(entries)})</span></summary>'
            f'<div class="json-children">{children}</div></details>'
        )

    def json_section(title: str, value: object) -> str:
        heading = f"<h4>{html.escape(title)}</h4>"
        if value is None:
            return heading + '<p class="muted">Nicht verfügbar</p>'
        raw = html.escape(json.dumps(value, ensure_ascii=False, indent=2))
        return (
            f'{heading}<div class="json-viewer">{json_tree(value, root=True)}</div>'
            f'<details class="json-raw"><summary>Rohes JSON anzeigen</summary><pre>{raw}</pre></details>'
        )

    def format_until(value: float) -> str:
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return f"Unix {value}"

    rate_limit_message = ""
    if rate_limit and rate_limit[0] > time.time():
        rate_limit_message = (
            f'<p class="error">Träwelling-Wartezeit für alle Importe bis '
            f'{text(format_until(rate_limit[0]))} (UTC).</p>'
        )

    rows = []
    for row in failures:
        journey_id = int(row["journey_id"])
        if row["diagnostics"] is None:
            details = "<p>Für diesen älteren Fehler sind keine Details gespeichert.</p>"
        else:
            diagnostics = json.loads(row["diagnostics"])
            details = (
                f'<p>Betreiberquelle: {text(diagnostics["operator_source"])} · '
                f'Erstellte Trip-ID: {text(diagnostics["created_trip_id"])}</p>'
                + json_section("Travelynx-History", diagnostics["travelynx_history"])
                + json_section("Travelynx-Fahrt", diagnostics["travelynx_journey"])
                + json_section("Träwelling-Trip-Payload", diagnostics["trip_payload"])
                + json_section("Träwelling-Check-in-Payload", diagnostics["checkin_payload"])
                + json_section("Träwelling-Fehlerantwort", diagnostics["traewelling_response"])
            )
        if row["attempts_since_reset"] >= MAX_SYNC_FAILURES:
            status = (
                '<strong class="error">Pausiert</strong>'
                '<form method="post" action="/retry">'
                f'<input type="hidden" name="token" value="{html.escape(csrf_token, quote=True)}">'
                f'<input type="hidden" name="user" value="{html.escape(row["user_name"], quote=True)}">'
                f'<input type="hidden" name="journey_id" value="{journey_id}">'
                '<button type="submit">Erneut versuchen</button></form>'
            )
        elif row["retry_not_before"] is not None and row["retry_not_before"] > time.time():
            status = f'Wartet bis {text(format_until(row["retry_not_before"]))}'
        else:
            status = "Beim nächsten Durchlauf"
        if row["refresh_stations_requested"]:
            station_action = '<span class="muted">Bahnhofs-Neusuche vorgemerkt</span>'
        else:
            station_action = (
                '<form method="post" action="/refresh-stations">'
                f'<input type="hidden" name="token" value="{html.escape(csrf_token, quote=True)}">'
                f'<input type="hidden" name="user" value="{html.escape(row["user_name"], quote=True)}">'
                f'<input type="hidden" name="journey_id" value="{journey_id}">'
                '<button type="submit">Bahnhöfe neu suchen &amp; erneut versuchen</button></form>'
            )
        rows.append(
            f'<tr><td>{text(row["user_name"])}</td>'
            f'<td><a href="https://travelynx.de/journey/{journey_id}" '
            f'target="_blank" rel="noopener noreferrer">{journey_id}</a><br>'
            f'<span class="muted">{text(row["origin"])} → {text(row["destination"])}</span></td>'
            f'<td>{text(row["stage"])}<br><span class="error">{text(row["error"])}</span></td>'
            f'<td>{text(row["operator_name"])}<br><span class="muted">'
            f'ID: {text(row["operator_id"])}</span></td>'
            f'<td>{row["attempts"]}</td>'
            f'<td>{row["attempts_since_reset"]} / {MAX_SYNC_FAILURES}<br>{status}</td>'
            f'<td>{text(row["last_failed_at"])}</td></tr>'
            f'<tr class="details-row"><td colspan="7"><div class="station-refresh">{station_action}</div>'
            f'<details class="failure-details">'
            f'<summary>Details anzeigen</summary>{details}</details></td></tr>'
        )
    if not rows:
        rows.append('<tr><td colspan="7" class="empty">Keine erfassten Fehler.</td></tr>')

    return f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Import-Dashboard</title>
  <style>
    :root {{ color-scheme: light; font-family: system-ui, sans-serif; color: #17243b; background: #f3f6fa; }}
    body {{ margin: 0; }} main {{ max-width: 1200px; margin: auto; padding: 2rem 1rem; }}
    h1 {{ margin-bottom: .3rem; }} h2 {{ margin-top: 2rem; }}
    .muted, .hint {{ color: #596a80; }} .cards {{ display: flex; flex-wrap: wrap; gap: 1rem; margin-top: 1.5rem; }}
    .card {{ background: white; border: 1px solid #dce4ee; border-radius: .7rem; padding: 1rem 1.4rem; min-width: 12rem; }}
    .number {{ font-size: 2rem; font-weight: 700; display: block; }} .failed {{ color: #a3342d; }}
    .table {{ overflow-x: auto; background: white; border: 1px solid #dce4ee; border-radius: .7rem; }}
    table {{ width: 100%; border-collapse: collapse; text-align: left; }}
    th, td {{ padding: .8rem; border-bottom: 1px solid #e7edf4; vertical-align: top; }}
    th {{ background: #f8fafc; }} td {{ overflow-wrap: anywhere; }} .error {{ color: #9b302b; }}
    .empty {{ text-align: center; padding: 2rem; color: #596a80; }} a {{ color: #145bb2; }}
    summary {{ cursor: pointer; color: #145bb2; }}
    .details-row td {{ padding-top: .4rem; background: #fafcff; }}
    .station-refresh {{ margin-bottom: .5rem; }} .station-refresh button {{ white-space: normal; }}
    .json-viewer, pre {{ max-height: 25rem; overflow: auto; background: #f3f6fa;
      padding: .7rem; border-radius: .4rem; font-family: monospace; overflow-wrap: anywhere; }}
    .json-node summary {{ color: inherit; }}
    .json-children {{ margin-left: 1.2rem; padding-left: .6rem; border-left: 1px solid #ced9e6; }}
    .json-leaf {{ white-space: pre-wrap; }} .json-key {{ color: #145bb2; }}
    .json-raw {{ margin-top: .5rem; }} pre {{ white-space: pre-wrap; }}
    h4 {{ margin-bottom: .3rem; }}
  </style>
  <script>
    setInterval(() => {{
      if (!document.querySelector(".failure-details[open]")) window.location.reload();
    }}, 60000);
  </script>
</head>
<body><main>
  <h1>Import-Dashboard</h1>
  <p class="hint">Travelynx → Träwelling · Aktualisiert sich jede Minute</p>
  {rate_limit_message}
  <div class="cards">
    <div class="card"><span class="number">{imported}</span>Erfolgreich übertragen</div>
    <div class="card"><span class="number failed">{len(failures)}</span>Noch nicht erfolgreich</div>
  </div>
  <h2>Fehlgeschlagene Fahrten</h2>
  <p class="hint">Fehler werden seit Aktivierung des Dashboards erfasst. Versuche zählen fehlgeschlagene
  Sync-Durchläufe, nicht einzelne HTTP-Anfragen. Nach drei Fehlversuchen pausiert die Fahrt.
  Erneut freigegebene Fahrten und vorgemerkte Bahnhofs-Neusuchen starten beim nächsten Durchlauf;
  eine Wartezeit nach HTTP 429 bleibt bestehen.</p>
  <div class="table"><table>
    <thead><tr><th>Benutzer</th><th>Fahrt / Strecke</th><th>Schritt / letzter Fehler</th>
      <th>Betreiber / ID</th><th>Fehlversuche gesamt</th><th>Aktuelles Limit / Status</th>
      <th>Zuletzt fehlgeschlagen (UTC)</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
</main></body></html>"""


def parse_host(value: str) -> Tuple[str, Optional[int]]:
    if any(char.isspace() for char in value):
        raise ValueError("Invalid host")
    host = urlsplit("//" + value)
    if (
        not host.hostname or host.username is not None or host.password is not None
        or host.path or host.query or host.fragment
    ):
        raise ValueError("Invalid host")
    return host.hostname, host.port


def parse_origin(value: str) -> Tuple[str, str, int]:
    if any(char.isspace() for char in value):
        raise ValueError("Invalid origin")
    origin = urlsplit(value)
    if (
        origin.scheme not in ("http", "https") or not origin.netloc
        or origin.path not in ("", "/") or origin.query or origin.fragment
    ):
        raise ValueError("Invalid origin")
    hostname, port = parse_host(origin.netloc)
    return origin.scheme, hostname, port if port is not None else (443 if origin.scheme == "https" else 80)


def make_handler(db_path: str, dashboard_origin: str = ""):
    trusted_origin = parse_origin(dashboard_origin) if dashboard_origin else None
    csrf_token = secrets.token_urlsafe(32)

    class DashboardHandler(BaseHTTPRequestHandler):
        def is_allowed_host(self) -> bool:
            try:
                hostname, port = parse_host(self.headers.get("Host", ""))
            except ValueError:
                return False
            if hostname in ("localhost", "127.0.0.1", "::1"):
                return True
            if trusted_origin is None:
                return False
            scheme, trusted_host, trusted_port = trusted_origin
            actual_port = port if port is not None else (443 if scheme == "https" else 80)
            return (hostname, actual_port) == (trusted_host, trusted_port)

        def is_allowed_origin(self) -> bool:
            try:
                scheme, origin_host, origin_port = parse_origin(self.headers.get("Origin", ""))
                host, port = parse_host(self.headers.get("Host", ""))
            except ValueError:
                return False
            actual_port = port if port is not None else (443 if scheme == "https" else 80)
            if (host, actual_port) != (origin_host, origin_port):
                return False
            return (
                (scheme == "http" and host in ("localhost", "127.0.0.1", "::1"))
                or (scheme, origin_host, origin_port) == trusted_origin
            )

        def do_GET(self) -> None:
            if not self.is_allowed_host():
                self.send_error(403)
                return
            if urlsplit(self.path).path != "/":
                self.send_error(404)
                return
            try:
                body = render_dashboard(db_path, csrf_token).encode("utf-8")
            except sqlite3.Error:
                logging.exception("Could not read dashboard state")
                self.send_error(503, "Dashboard state unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            action = urlsplit(self.path).path
            if action not in ("/retry", "/refresh-stations"):
                self.send_error(404)
                return
            if not self.is_allowed_origin():
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid body length")
                if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    raise ValueError("Invalid content type")
                form = parse_qs(
                    self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=3,
                )
                if any(len(form.get(key, [])) != 1 for key in ("token", "user", "journey_id")):
                    raise ValueError("Invalid form")
                user_name = form["user"][0]
                journey_id = int(form["journey_id"][0])
            except (ValueError, UnicodeDecodeError):
                self.send_error(400)
                return
            if not hmac.compare_digest(form["token"][0].encode("utf-8"), csrf_token.encode("ascii")):
                self.send_error(403)
                return
            try:
                uri = Path(db_path).resolve().as_uri() + "?mode=rw"
                with closing(sqlite3.connect(uri, uri=True)) as conn:
                    with conn:
                        if action == "/retry":
                            updated = conn.execute(
                                "UPDATE import_failures SET attempts_since_reset = 0 "
                                "WHERE user_name = ? AND journey_id = ? AND attempts_since_reset >= ?",
                                (user_name, journey_id, MAX_SYNC_FAILURES),
                            ).rowcount
                        else:
                            updated = conn.execute(
                                "UPDATE import_failures SET attempts_since_reset = 0, "
                                "refresh_stations_requested = 1 "
                                "WHERE user_name = ? AND journey_id = ? AND refresh_stations_requested = 0",
                                (user_name, journey_id),
                            ).rowcount
                            if updated:
                                row = conn.execute(
                                    "SELECT diagnostics FROM import_failures WHERE user_name = ? AND journey_id = ?",
                                    (user_name, journey_id),
                                ).fetchone()
                                diagnostics = json.loads(row[0]) if row[0] is not None else {}
                                if not isinstance(diagnostics, dict):
                                    raise ValueError("Invalid stored diagnostics")
                                evas = journey_station_evas(diagnostics.get("travelynx_journey"))
                                conn.executemany(
                                    "DELETE FROM station_cache WHERE eva = ?", ((eva,) for eva in evas),
                                )
                                logging.info(
                                    "Station refresh queued user=%s journey_id=%s cached_entries=%s",
                                    user_name, journey_id, len(evas),
                                )
            except (sqlite3.Error, ValueError):
                logging.exception("Could not resume failed import")
                self.send_error(503, "Dashboard state unavailable")
                return
            if not updated:
                self.send_error(409, "Import cannot be resumed or station refresh is already pending")
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

    return DashboardHandler


def start_dashboard(db_path: str) -> None:
    port = int(os.getenv("DASHBOARD_PORT", "8080"))
    if port == 0:
        logging.info("Dashboard disabled")
        return
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    origin = os.getenv("DASHBOARD_ORIGIN", "")
    server = ThreadingHTTPServer((host, port), make_handler(db_path, origin))
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    logging.info("Dashboard listening on %s:%s", host, port)
