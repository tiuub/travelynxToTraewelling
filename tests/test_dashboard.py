import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import urlopen

from app.dashboard import make_handler, render_dashboard
from app.main import StateStore, TraewellingClient, TraewellingRequestError, UserConfig, sync_one_user


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.directory.name) / "state.db")
        self.store = StateStore(self.db_path)
        self.user = UserConfig("Alice", "alice", "password", "token", True, None, None, 0, 0)

    def tearDown(self):
        self.store.conn.close()
        self.directory.cleanup()

    def test_failed_syncs_are_counted_and_removed_on_success(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 42, "checkin_ts": 1}]
        travelynx.get_journey.side_effect = ValueError("<script>token password</script>")

        sync_one_user(self.user, self.store, travelynx, Mock())
        sync_one_user(self.user, self.store, travelynx, Mock())
        page = render_dashboard(self.db_path)
        self.assertIn("Fahrt laden", page)
        self.assertIn("&lt;script&gt;[redacted] [redacted]&lt;/script&gt;", page)
        self.assertNotIn("<script>token", page)
        self.assertIn("<td>2</td>", page)
        self.assertIn('journey/42"', page)

        self.store.mark_transferred("Alice", 42, 10, 11)
        page = render_dashboard(self.db_path)
        self.assertIn('class="number">1</span>Erfolgreich', page)
        self.assertIn('class="number failed">0</span>', page)
        self.assertNotIn('journey/42"', page)

    def test_failure_details_update_without_losing_attempt_count(self):
        self.store.record_failure(self.user, 1, "Fahrt laden", ValueError("first"), {}, None, None)
        self.store.record_failure(
            self.user, 1, "Fahrt erstellen", ValueError("operator invalid"),
            {"from_name": "A", "to_name": "B"}, "Operator", "op-1",
        )
        page = render_dashboard(self.db_path)
        for value in ("Fahrt erstellen", "operator invalid", "A → B", "Operator", "op-1", "<td>2</td>"):
            self.assertIn(value, page)
        self.assertNotIn("ValueError: first", page)

    def test_existing_database_is_migrated_without_losing_transfers(self):
        legacy_path = str(Path(self.directory.name) / "legacy.db")
        with closing(sqlite3.connect(legacy_path)) as conn:
            with conn:
                conn.execute(
                    "CREATE TABLE transfers (user_name TEXT NOT NULL, journey_id INTEGER NOT NULL, "
                    "trip_id INTEGER, checkin_id INTEGER, transferred_at TEXT NOT NULL, "
                    "PRIMARY KEY (user_name, journey_id))"
                )
                conn.execute("INSERT INTO transfers VALUES ('Alice', 9, 10, 11, '2026-01-01')")
                conn.execute(
                    "CREATE TABLE import_failures (user_name TEXT NOT NULL, journey_id INTEGER NOT NULL, "
                    "attempts INTEGER NOT NULL, last_failed_at TEXT NOT NULL, stage TEXT NOT NULL, "
                    "error TEXT NOT NULL, origin TEXT, destination TEXT, operator_name TEXT, operator_id TEXT, "
                    "PRIMARY KEY (user_name, journey_id))"
                )
                conn.execute(
                    "INSERT INTO import_failures VALUES ('Alice', 8, 2, '2026-01-01', "
                    "'Fahrt laden', 'Error', NULL, NULL, NULL, NULL)"
                )
        legacy = StateStore(legacy_path)
        try:
            self.assertTrue(legacy.is_transferred("Alice", 9))
            self.assertIn('class="number">1</span>Erfolgreich', render_dashboard(legacy_path))
            self.assertIn("Für diesen älteren Fehler sind keine Details gespeichert", render_dashboard(legacy_path))
        finally:
            legacy.conn.close()

    def test_operator_context_is_kept_until_a_successful_sync(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}]
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "from_name": "A", "to_name": "B",
            "sched_arr_ts": 1, "route": [["A", 1, {}], ["B", 2, {}]],
            "user_data": {"operators": ["Rail Co"]},
        }
        traewelling = Mock()
        traewelling.resolve_operator.return_value = "operator-id"
        traewelling.create_trip.side_effect = [RuntimeError("HTTP 422: invalid operator"), 123]
        traewelling.create_checkin.return_value = 456
        timing = {
            "arrival_planned": 1, "arrival_real": 1,
            "departure_planned": 1, "departure_real": 1,
        }
        with patch("app.main.resolve_station_id", return_value="station"), \
             patch("app.main.build_route_times", return_value=[timing, timing]):
            sync_one_user(self.user, self.store, travelynx, traewelling)
            page = render_dashboard(self.db_path)
            for value in ("Fahrt erstellen", "HTTP 422: invalid operator", "Rail Co", "operator-id"):
                self.assertIn(value, page)
            sync_one_user(self.user, self.store, travelynx, traewelling)
        self.assertTrue(self.store.is_transferred("Alice", 7))
        self.assertNotIn("invalid operator", render_dashboard(self.db_path))

    def test_failed_checkin_stores_raw_payloads_and_server_response(self):
        travelynx = Mock()
        history = {"id": 7, "checkin_ts": 1, "note": "<script>history</script>"}
        journey = {
            "from_eva": 1, "to_eva": 2, "from_name": "A", "to_name": "B",
            "sched_arr_ts": 1, "route": [["A", 1, {}], ["B", 2, {}]],
            "user_data": {"operators": ["Rail Co"]},
        }
        travelynx.get_history.return_value = [history]
        travelynx.get_journey.return_value = journey
        traewelling = Mock()
        traewelling.resolve_operator.return_value = "operator-id"
        traewelling.create_trip.return_value = 123
        response_body = '{"error": "details <not html>"}'
        traewelling.create_checkin.side_effect = TraewellingRequestError(422, response_body)
        timing = {
            "arrival_planned": 1, "arrival_real": 1,
            "departure_planned": 1, "departure_real": 1,
        }
        with patch("app.main.resolve_station_id", return_value="station"), \
             patch("app.main.build_route_times", return_value=[timing, timing]):
            sync_one_user(self.user, self.store, travelynx, traewelling)
        details = json.loads(self.store.conn.execute("SELECT diagnostics FROM import_failures").fetchone()[0])
        self.assertEqual(details["travelynx_history"], history)
        self.assertEqual(details["travelynx_journey"], journey)
        self.assertEqual(details["trip_payload"], traewelling.create_trip.call_args.args[1])
        self.assertEqual(details["checkin_payload"], traewelling.create_checkin.call_args.args[1])
        self.assertEqual(details["traewelling_response"], {"status": 422, "body": response_body})
        self.assertEqual(details["created_trip_id"], 123)
        page = render_dashboard(self.db_path)
        self.assertIn("&lt;script&gt;history&lt;/script&gt;", page)
        self.assertNotIn("<script>history</script>", page)
        self.assertIn("details &lt;not html&gt;", page)
        self.assertIn("journey.user_data.operators", page)

    def test_http_error_preserves_full_response(self):
        client = TraewellingClient(1, 3, "", "")
        response = Mock(status_code=422, text="x" * 300)
        with patch("app.main.requests.post", return_value=response):
            with self.assertRaises(TraewellingRequestError) as error:
                client.create_trip(self.user, {"operatorId": "operator-id"})
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(error.exception.response_body, "x" * 300)

    def test_http_dashboard_is_read_only_and_handles_missing_database(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.db_path))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("Keine erfassten Fehler", response.read().decode("utf-8"))
        with self.assertRaises(HTTPError) as error:
            urlopen(base + "/missing")
        self.assertEqual(error.exception.code, 404)
        with patch("app.dashboard.render_dashboard", side_effect=sqlite3.OperationalError("unavailable")):
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/")
            self.assertEqual(error.exception.code, 503)

        missing = str(Path(self.directory.name) / "missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            render_dashboard(missing)
        self.assertFalse(Path(missing).exists())


if __name__ == "__main__":
    unittest.main()
