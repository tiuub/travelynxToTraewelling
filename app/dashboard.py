import html
import logging
import os
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


def render_dashboard(db_path: str) -> str:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        imported = conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
        failures = conn.execute(
            """
            SELECT user_name, journey_id, attempts, last_failed_at, stage, error,
                   origin, destination, operator_name, operator_id
            FROM import_failures ORDER BY last_failed_at DESC
            """
        ).fetchall()

    def text(value: object) -> str:
        return html.escape(str(value) if value else "–")

    rows = []
    for row in failures:
        journey_id = int(row["journey_id"])
        rows.append(
            f'<tr><td>{text(row["user_name"])}</td>'
            f'<td><a href="https://travelynx.de/journey/{journey_id}" '
            f'target="_blank" rel="noopener noreferrer">{journey_id}</a><br>'
            f'<span class="muted">{text(row["origin"])} → {text(row["destination"])}</span></td>'
            f'<td>{text(row["stage"])}<br><span class="error">{text(row["error"])}</span></td>'
            f'<td>{text(row["operator_name"])}<br><span class="muted">'
            f'ID: {text(row["operator_id"])}</span></td>'
            f'<td>{row["attempts"]}</td><td>{text(row["last_failed_at"])}</td></tr>'
        )
    if not rows:
        rows.append('<tr><td colspan="6" class="empty">Keine erfassten Fehler.</td></tr>')

    return f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="60">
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
  </style>
</head>
<body><main>
  <h1>Import-Dashboard</h1>
  <p class="hint">Travelynx → Träwelling · Aktualisiert sich jede Minute</p>
  <div class="cards">
    <div class="card"><span class="number">{imported}</span>Erfolgreich übertragen</div>
    <div class="card"><span class="number failed">{len(failures)}</span>Noch nicht erfolgreich</div>
  </div>
  <h2>Fehlgeschlagene Fahrten</h2>
  <p class="hint">Fehler werden seit Aktivierung des Dashboards erfasst. Versuche zählen fehlgeschlagene
  Sync-Durchläufe, nicht einzelne HTTP-Anfragen. Überspringen erzeugt keinen neuen Fehler.</p>
  <div class="table"><table>
    <thead><tr><th>Benutzer</th><th>Fahrt / Strecke</th><th>Schritt / letzter Fehler</th>
      <th>Betreiber / ID</th><th>Fehlversuche</th><th>Zuletzt fehlgeschlagen (UTC)</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
</main></body></html>"""


def make_handler(db_path: str):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if urlsplit(self.path).path != "/":
                self.send_error(404)
                return
            try:
                body = render_dashboard(db_path).encode("utf-8")
            except sqlite3.Error:
                logging.exception("Could not read dashboard state")
                self.send_error(503, "Dashboard state unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

    return DashboardHandler


def start_dashboard(db_path: str) -> None:
    port = int(os.getenv("DASHBOARD_PORT", "8080"))
    if port == 0:
        logging.info("Dashboard disabled")
        return
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), make_handler(db_path))
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    logging.info("Dashboard listening on %s:%s", host, port)
