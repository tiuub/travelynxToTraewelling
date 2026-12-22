import http.client
import json
import re
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.dashboard import make_handler, render_dashboard
from app.main import StateStore, TraewellingClient, TraewellingRequestError, UserConfig, sync_one_user
from app.stations import journey_station_evas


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
            self.assertEqual(
                legacy.conn.execute(
                    "SELECT attempts, attempts_since_reset, refresh_stations_requested FROM import_failures"
                ).fetchone(),
                (2, 0, 0),
            )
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

    def test_details_span_table_and_json_tree_preserves_raw_values(self):
        history = {"nested": {"<script>": [9007199254740993, None, False]}, "empty": []}
        diagnostics = {
            "travelynx_history": history, "travelynx_journey": None,
            "operator_source": None, "created_trip_id": None, "trip_payload": None,
            "checkin_payload": None, "traewelling_response": None,
        }
        self.store.record_failure(self.user, 7, "Fahrt laden", ValueError("error"), {}, None, None, diagnostics)
        page = render_dashboard(self.db_path)
        self.assertIn('<tr class="details-row"><td colspan="7">', page)
        self.assertIn('<details class="failure-details">', page)
        self.assertIn('<details class="json-node" open>', page)
        self.assertIn('<details class="json-node"><summary>', page)
        self.assertIn("9007199254740993", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>:", page)

        class PreParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.inside_pre = False
                self.raw = ""

            def handle_starttag(self, tag, attrs):
                if tag == "pre":
                    self.inside_pre = True

            def handle_endtag(self, tag):
                if tag == "pre":
                    self.inside_pre = False

            def handle_data(self, data):
                if self.inside_pre:
                    self.raw += data

        parser = PreParser()
        parser.feed(page)
        self.assertEqual(json.loads(parser.raw), history)

    def test_http_error_preserves_full_response(self):
        client = TraewellingClient(1, 3, "", "")
        response = Mock(status_code=422, text="x" * 300)
        with patch("app.main.requests.post", return_value=response):
            with self.assertRaises(TraewellingRequestError) as error:
                client.create_trip(self.user, {"operatorId": "operator-id"})
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(error.exception.response_body, "x" * 300)

    def test_limit_pauses_after_three_failures_until_dashboard_reset(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 42, "checkin_ts": 1}]
        travelynx.get_journey.side_effect = ValueError("unavailable")
        for _ in range(5):
            sync_one_user(self.user, self.store, travelynx, Mock())
        self.assertEqual(travelynx.get_journey.call_count, 3)
        self.assertEqual(
            self.store.conn.execute("SELECT attempts, attempts_since_reset FROM import_failures").fetchone(),
            (3, 3),
        )

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.db_path))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/") as response:
            page = response.read().decode("utf-8")
        self.assertIn("Pausiert", page)
        self.assertIn("Erneut versuchen", page)
        match = re.search(r'name="token" value="([^"]+)"', page)
        if match is None:
            self.fail("Retry token missing")
        token = match.group(1)

        def post(origin, form):
            body = urlencode(form).encode("utf-8")
            return urlopen(Request(base + "/retry", data=body, headers={"Origin": origin}))

        form = {"user": "Alice", "journey_id": 42, "token": token}
        with self.assertRaises(HTTPError) as error:
            post("http://attacker.example", form)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        with self.assertRaises(HTTPError) as error:
            post(base, {**form, "token": "wrong"})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        self.assertEqual(self.store.conn.execute("SELECT attempts_since_reset FROM import_failures").fetchone()[0], 3)
        with post(base, form) as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(HTTPError) as error:
            post(base, form)
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertEqual(
            self.store.conn.execute("SELECT attempts, attempts_since_reset FROM import_failures").fetchone(),
            (3, 0),
        )
        sync_one_user(self.user, self.store, travelynx, Mock())
        self.assertEqual(travelynx.get_journey.call_count, 4)
        self.assertEqual(
            self.store.conn.execute("SELECT attempts, attempts_since_reset FROM import_failures").fetchone(),
            (4, 1),
        )

    def test_rate_limit_wait_survives_reset_and_blocks_sync(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 42, "checkin_ts": 1}]
        travelynx.get_journey.side_effect = ValueError("unavailable")
        for _ in range(3):
            self.store.record_failure(
                self.user, 42, "Fahrt erstellen", ValueError("rate limited"), {}, None, None,
                retry_not_before=2000,
            )
        with self.store.conn:
            self.store.conn.execute("UPDATE import_failures SET attempts_since_reset = 0")
        with patch("app.main.time.time", return_value=1999):
            sync_one_user(self.user, self.store, travelynx, Mock())
        travelynx.get_journey.assert_not_called()
        with patch("app.main.time.time", return_value=2000):
            sync_one_user(self.user, self.store, travelynx, Mock())
        travelynx.get_journey.assert_called_once()

    def test_station_refresh_button_retries_with_fresh_journey_stations(self):
        old_journey = {
            "from_eva": 10, "to_eva": 20,
            "route": [["A", 1, {}], ["B", 2, {}], ["C", 3, {}]],
        }
        diagnostics = {
            "travelynx_journey": old_journey, "travelynx_history": None,
            "operator_source": None, "created_trip_id": None, "trip_payload": None,
            "checkin_payload": None, "traewelling_response": None,
        }
        for eva in (1, 2, 3, 4, 10, 20, 99):
            self.store.set_station_id(eva, f"old-{eva}")
        for _ in range(3):
            self.store.record_failure(
                self.user, 7, "Fahrt erstellen", ValueError("invalid stopover"),
                old_journey, None, None, diagnostics, retry_not_before=1000,
            )

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.db_path))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/") as response:
            page = response.read().decode("utf-8")
        self.assertIn("Bahnhöfe neu suchen &amp; erneut versuchen", page)
        match = re.search(r'name="token" value="([^"]+)"', page)
        if match is None:
            self.fail("Token missing")

        def post(origin, token):
            body = urlencode({"user": "Alice", "journey_id": 7, "token": token}).encode("utf-8")
            return urlopen(Request(base + "/refresh-stations", data=body, headers={"Origin": origin}))

        with self.assertRaises(HTTPError) as error:
            post("http://attacker.example", match.group(1))
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        with self.assertRaises(HTTPError) as error:
            post(base, "wrong")
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        self.assertEqual(self.store.get_station_id(2), "old-2")
        with post(base, match.group(1)) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("Bahnhofs-Neusuche vorgemerkt", response.read().decode("utf-8"))
        with self.assertRaises(HTTPError) as error:
            post(base, match.group(1))
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertEqual(
            self.store.conn.execute(
                "SELECT attempts, attempts_since_reset, refresh_stations_requested, retry_not_before "
                "FROM import_failures"
            ).fetchone(),
            (3, 0, 1, 1000),
        )
        for eva in (1, 2, 3, 10, 20):
            self.assertIsNone(self.store.get_station_id(eva))
        self.assertEqual(self.store.get_station_id(4), "old-4")
        self.assertEqual(self.store.get_station_id(99), "old-99")

        # Another journey may refill a shared cache entry before this retry.
        self.store.set_station_id(2, "stale-again")
        current_journey = {
            **old_journey, "sched_arr_ts": 1, "from_name": "Start", "to_name": "Ziel",
            "route": [["A", 1, {}], ["B", 2, {}], ["Neu", 4, {}], ["C", 3, {}]],
        }
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}]
        travelynx.get_journey.return_value = current_journey
        traewelling = Mock()
        traewelling.get_station_by_name.side_effect = lambda user, name, eva, lat, lon: f"fresh-{eva}"
        traewelling.resolve_operator.return_value = "operator"
        traewelling.create_trip.return_value = 123
        traewelling.create_checkin.return_value = 456
        timing = {
            "arrival_planned": 1, "arrival_real": 1,
            "departure_planned": 1, "departure_real": 1,
        }
        with patch("app.main.build_route_times", return_value=[timing] * 4):
            sync_one_user(self.user, self.store, travelynx, traewelling)
        payload = traewelling.create_trip.call_args.args[1]
        self.assertEqual(payload["originId"], "fresh-1")
        self.assertEqual(payload["destinationId"], "fresh-3")
        self.assertEqual([stop["stationId"] for stop in payload["stopovers"]], ["fresh-2", "fresh-4"])
        checkin = traewelling.create_checkin.call_args.args[1]
        self.assertEqual((checkin["start"], checkin["destination"]), ("fresh-10", "fresh-20"))
        self.assertTrue(self.store.is_transferred("Alice", 7))
        self.assertEqual(self.store.get_station_id(99), "old-99")

    def test_station_refresh_remains_pending_if_journey_cannot_be_imported_yet(self):
        self.store.record_failure(self.user, 7, "Fahrt laden", ValueError("error"), {}, None, None)
        with self.store.conn:
            self.store.conn.execute("UPDATE import_failures SET refresh_stations_requested = 1")
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}]
        travelynx.get_journey.side_effect = ValueError("offline")
        sync_one_user(self.user, self.store, travelynx, Mock())
        self.assertEqual(self.store.conn.execute(
            "SELECT refresh_stations_requested FROM import_failures"
        ).fetchone()[0], 1)

    def test_station_refresh_works_without_old_details_and_respects_rate_limit(self):
        self.store.set_station_id(1, "old")
        for _ in range(3):
            self.store.record_failure(
                self.user, 7, "Fahrt laden", ValueError("error"), {}, None, None,
                retry_not_before=2000,
            )
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.db_path))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/") as response:
            page = response.read().decode("utf-8")
        match = re.search(r'name="token" value="([^"]+)"', page)
        if match is None:
            self.fail("Token missing")
        form = urlencode({"user": "Alice", "journey_id": 7, "token": match.group(1)}).encode("utf-8")
        with urlopen(Request(base + "/refresh-stations", data=form, headers={"Origin": base})):
            pass
        self.assertEqual(self.store.get_station_id(1), "old")
        self.store.conn.close()
        self.store = StateStore(self.db_path)
        self.assertEqual(self.store.conn.execute(
            "SELECT attempts_since_reset, refresh_stations_requested, retry_not_before FROM import_failures"
        ).fetchone(), (0, 1, 2000))

        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}]
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "from_name": "A", "to_name": "B", "sched_arr_ts": 1,
            "route": [["A", 1, {}], ["B", 2, {}]],
        }
        traewelling = Mock()
        traewelling.get_station_by_name.return_value = "fresh"
        with patch("app.main.time.time", return_value=1999):
            sync_one_user(self.user, self.store, travelynx, traewelling)
        travelynx.get_journey.assert_not_called()
        with patch("app.main.time.time", return_value=2000), \
             patch("app.main.build_route_times", return_value=None):
            sync_one_user(self.user, self.store, travelynx, traewelling)
        self.assertEqual(self.store.get_station_id(1), "fresh")
        self.assertEqual(self.store.conn.execute(
            "SELECT refresh_stations_requested FROM import_failures"
        ).fetchone()[0], 1)

        travelynx.get_journey.side_effect = None
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "sched_arr_ts": 1,
            "route": [["A", 1, {}], ["B", 2, {}]],
        }
        traewelling = Mock()
        traewelling.get_station_by_name.return_value = "station"
        with patch("app.main.build_route_times", return_value=None):
            sync_one_user(self.user, self.store, travelynx, traewelling)
        self.assertEqual(self.store.conn.execute(
            "SELECT refresh_stations_requested FROM import_failures"
        ).fetchone()[0], 1)

    def test_station_evas_ignore_invalid_route_values(self):
        journey = {
            "from_eva": "123", "to_eva": None,
            "route": [["A", "456"], ["B", "invalid"], [], "bad", ["C", "00123"]],
        }
        self.assertEqual(journey_station_evas(journey), {"123", "456"})

    def test_server_500_stops_after_three_sync_requests(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}]
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "sched_arr_ts": 1,
            "route": [["A", 1, {}], ["B", 2, {}]],
        }
        client = TraewellingClient(1, 3, "", "")
        timing = {
            "arrival_planned": 1, "arrival_real": 1,
            "departure_planned": 1, "departure_real": 1,
        }
        response = Mock(status_code=500, text="server error")
        with patch.object(client, "resolve_operator", return_value="operator-id"), \
             patch("app.main.resolve_station_id", return_value="station"), \
             patch("app.main.build_route_times", return_value=[timing, timing]), \
             patch("app.main.requests.post", return_value=response) as post, \
             patch("app.main.time.sleep") as sleep:
            for _ in range(5):
                sync_one_user(self.user, self.store, travelynx, client)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(travelynx.get_journey.call_count, 3)
        self.assertEqual(
            self.store.conn.execute("SELECT attempts, attempts_since_reset FROM import_failures").fetchone(),
            (3, 3),
        )
        sleep.assert_not_called()

    def test_http_429_cooldown_is_saved_and_survives_reopen(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [
            {"id": 7, "checkin_ts": 1}, {"id": 8, "checkin_ts": 2},
        ]
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "sched_arr_ts": 1,
            "route": [["A", 1, {}], ["B", 2, {}]],
        }
        client = TraewellingClient(1, 3, "", "")
        timing = {
            "arrival_planned": 1, "arrival_real": 1,
            "departure_planned": 1, "departure_real": 1,
        }
        response = Mock(status_code=429, text="rate limited", headers={"Retry-After": "3"})
        with patch.object(client, "resolve_operator", return_value="operator-id"), \
             patch("app.main.resolve_station_id", return_value="station"), \
             patch("app.main.build_route_times", return_value=[timing, timing]), \
             patch("app.main.requests.post", return_value=response) as post, \
             patch("app.main.time.time", return_value=1000):
            sync_one_user(self.user, self.store, travelynx, client)
            self.store.conn.close()
            self.store = StateStore(self.db_path)
            sync_one_user(self.user, self.store, travelynx, client)
        self.assertEqual(post.call_count, 1)
        travelynx.get_journey.assert_called_once_with(self.user, 7)
        self.assertEqual(
            self.store.conn.execute("SELECT attempts_since_reset, retry_not_before FROM import_failures").fetchone(),
            (1, 1060),
        )
        self.assertEqual(
            self.store.conn.execute("SELECT retry_not_before FROM traewelling_rate_limit").fetchone()[0], 1060,
        )
        with patch("app.main.time.time", return_value=1059):
            self.assertTrue(self.store.is_retry_blocked("Alice", 7))
            self.assertTrue(self.store.is_retry_blocked("Alice", 8))
        with patch("app.main.time.time", return_value=1060):
            self.assertFalse(self.store.is_retry_blocked("Alice", 7))
            self.assertFalse(self.store.is_retry_blocked("Alice", 8))

    def test_station_lookup_429_pauses_all_imports_without_posting(self):
        travelynx = Mock()
        travelynx.get_history.return_value = [{"id": 7, "checkin_ts": 1}, {"id": 8, "checkin_ts": 2}]
        travelynx.get_journey.return_value = {
            "from_eva": 1, "to_eva": 2, "from_name": "A", "to_name": "B",
            "sched_arr_ts": 1, "route": [["A", 1, {}], ["B", 2, {}]],
        }
        client = TraewellingClient(1, 3, "", "")
        response = Mock(status_code=429, text="rate limited", headers={"Retry-After": "3600"})
        with patch("app.main.requests.get", return_value=response) as get, \
             patch("app.main.requests.post") as post, \
             patch("app.main.time.time", return_value=1000):
            sync_one_user(self.user, self.store, travelynx, client)
            self.assertIn("Wartezeit für alle Importe", render_dashboard(self.db_path))
        get.assert_called_once()
        post.assert_not_called()
        travelynx.get_journey.assert_called_once_with(self.user, 7)
        row = self.store.conn.execute(
            "SELECT stage, retry_not_before FROM import_failures WHERE journey_id = 7"
        ).fetchone()
        self.assertEqual(row, ("Bahnhöfe zuordnen", 4600))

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
        error.exception.close()
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(base + "/", headers={"Host": "attacker.example"}))
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        with patch("app.dashboard.render_dashboard", side_effect=sqlite3.OperationalError("unavailable")):
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/")
            self.assertEqual(error.exception.code, 503)
            error.exception.close()

        missing = str(Path(self.directory.name) / "missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            render_dashboard(missing)
        self.assertFalse(Path(missing).exists())

    def test_reverse_proxy_origin_allows_page_and_protected_retry(self):
        for origin, host in (
            ("https://dashboard.example.test:8443", "dashboard.example.test:8443"),
            ("http://dashboard.example.test:8085", "dashboard.example.test:8085"),
            ("https://dashboard.example.test", "dashboard.example.test"),
        ):
            with self.subTest(origin=origin):
                for _ in range(3):
                    self.store.record_failure(self.user, 42, "Fahrt laden", ValueError("error"), {}, None, None)
                server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.db_path, origin))
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def send(method, path, headers, body=None):
                        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port)) as connection:
                            connection.request(method, path, body=body, headers=headers)
                            response = connection.getresponse()
                            return response.status, response.read().decode("utf-8")

                    status, page = send("GET", "/", {"Host": host})
                    self.assertEqual(status, 200)
                    match = re.search(r'name="token" value="([^"]+)"', page)
                    if match is None:
                        self.fail("Retry token missing")
                    form = urlencode({"user": "Alice", "journey_id": 42, "token": match.group(1)})
                    headers = {
                        "Host": host, "Origin": origin,
                        "Content-Type": "application/x-www-form-urlencoded",
                    }
                    self.assertEqual(send("GET", "/", {"Host": "attacker.example"})[0], 403)
                    self.assertEqual(
                        send("POST", "/retry", {**headers, "Origin": "https://attacker.example"}, form)[0],
                        403,
                    )
                    wrong_scheme = origin.replace("https://", "http://") if origin.startswith("https:") else \
                        origin.replace("http://", "https://")
                    self.assertEqual(send("POST", "/retry", {**headers, "Origin": wrong_scheme}, form)[0], 403)
                    self.assertEqual(
                        send("POST", "/retry", headers, form.replace(match.group(1), "wrong"))[0], 403,
                    )
                    self.assertEqual(
                        self.store.conn.execute("SELECT attempts_since_reset FROM import_failures").fetchone()[0],
                        3,
                    )
                    self.assertEqual(send("POST", "/retry", headers, form)[0], 303)
                    self.assertEqual(
                        self.store.conn.execute("SELECT attempts_since_reset FROM import_failures").fetchone()[0],
                        0,
                    )
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()

    def test_invalid_reverse_proxy_origin_is_rejected(self):
        for origin in (
            "dashboard.example.test", "https://dashboard.example.test/path",
            "https://user:password@dashboard.example.test", "https://dashboard.example.test:abc",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    make_handler(self.db_path, origin)


if __name__ == "__main__":
    unittest.main()
