import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from app.main import StateStore, UserConfig, load_config, main, resolve_station_id


class StationCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = StateStore(str(Path(self.directory.name) / "state.db"))
        self.addCleanup(self.store.conn.close)
        self.now = datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)

    def put(self, eva, station_id, timestamp):
        with self.store.conn:
            self.store.conn.execute(
                "INSERT INTO station_cache (eva, station_id, updated_at) VALUES (?, ?, ?)",
                (str(eva), station_id, timestamp),
            )

    def test_expiry_is_exactly_48_hours_and_hits_do_not_extend_it(self):
        threshold = self.now - timedelta(hours=48)
        fresh = (threshold + timedelta(microseconds=1)).isoformat()
        self.put(1, "fresh", fresh)
        self.put(2, "expired", threshold.isoformat())
        self.put(3, "older", (threshold - timedelta(microseconds=1)).isoformat())
        self.put(4, "offset", threshold.astimezone(timezone(timedelta(hours=2))).isoformat())

        with patch("app.main.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            self.assertEqual(self.store.get_station_id(1), "fresh")
            for eva in (2, 3, 4):
                self.assertIsNone(self.store.get_station_id(eva))
        rows = self.store.conn.execute(
            "SELECT eva, updated_at FROM station_cache ORDER BY eva"
        ).fetchall()
        self.assertEqual(rows, [("1", fresh)])

    def test_config_defaults_preserve_existing_cache_durations(self):
        config_path = Path(self.directory.name) / "config.json"
        config_path.write_text("{}", encoding="utf-8")
        config = load_config(str(config_path))
        self.assertEqual(config.operators_cache_ttl_seconds, 86400)
        self.assertEqual(config.station_cache_ttl_seconds, 172800)

    def test_configured_station_ttl_is_applied_at_startup(self):
        config_path = Path(self.directory.name) / "config.json"
        config_path.write_text(json.dumps({
            "traewelling": {"station_cache_ttl_seconds": 3600, "operators_cache_ttl_seconds": 120},
            "users": [{
                "name": "Alice", "travelynx_username": "alice",
                "travelynx_password": "password", "traewelling_token": "token",
            }],
        }), encoding="utf-8")
        db_path = str(Path(self.directory.name) / "configured.db")
        with patch.dict("os.environ", {"CONFIG_PATH": str(config_path), "STATE_DB_PATH": db_path}), \
             patch("app.main.start_dashboard"), patch("app.main.run_loop") as run_loop:
            main()

        config, store = run_loop.call_args.args
        self.addCleanup(store.conn.close)
        self.assertEqual(config.operators_cache_ttl_seconds, 120)
        with store.conn:
            store.conn.executemany(
                "INSERT INTO station_cache (eva, station_id, updated_at) VALUES (?, ?, ?)",
                [
                    ("1", "fresh", (self.now - timedelta(seconds=3599)).isoformat()),
                    ("2", "expired", (self.now - timedelta(seconds=3600)).isoformat()),
                ],
            )
        with patch("app.main.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            self.assertEqual(store.get_station_id(1), "fresh")
            self.assertIsNone(store.get_station_id(2))

    def test_zero_station_ttl_disables_cache_reuse(self):
        store = StateStore(str(Path(self.directory.name) / "disabled.db"), station_cache_ttl_seconds=0)
        self.addCleanup(store.conn.close)
        with patch("app.main.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            store.set_station_id(1, "station")
            self.assertIsNone(store.get_station_id(1))

    def test_expired_station_is_fetched_again_and_new_mapping_is_cached(self):
        old = self.now - timedelta(hours=48)
        self.put(1, "old", old.isoformat())
        user = UserConfig("Alice", "alice", "password", "token", True, None, None, 0, 0)
        client = Mock()
        client.get_station_by_name.return_value = "new"

        with patch("app.main.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            self.assertEqual(resolve_station_id(self.store, client, user, 1, "Berlin", 52.0, 13.0), "new")
            self.assertEqual(resolve_station_id(self.store, client, user, 1, "Berlin", 52.0, 13.0), "new")
        client.get_station_by_name.assert_called_once_with(user, "Berlin", 1, 52.0, 13.0)
        self.assertEqual(
            self.store.conn.execute(
                "SELECT station_id, updated_at FROM station_cache WHERE eva = '1'"
            ).fetchone(),
            ("new", self.now.isoformat()),
        )

    def test_invalid_or_future_timestamps_are_reported_and_not_reused(self):
        self.put(1, "invalid", "not-a-date")
        self.put(2, "naive", "2026-01-03T11:00:00")
        self.put(3, "future", (self.now + timedelta(seconds=1)).isoformat())
        with patch("app.main.datetime", wraps=datetime) as clock, self.assertLogs(level="WARNING") as logs:
            clock.now.return_value = self.now
            for eva in (1, 2, 3):
                self.assertIsNone(self.store.get_station_id(eva))
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM station_cache").fetchone()[0], 0)

    def test_expired_station_is_not_reused_if_new_lookup_fails(self):
        self.put(1, "old", (self.now - timedelta(hours=49)).isoformat())
        user = UserConfig("Alice", "alice", "password", "token", True, None, None, 0, 0)
        client = Mock()
        client.get_station_by_name.return_value = None
        with patch("app.main.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            self.assertIsNone(resolve_station_id(self.store, client, user, 1, "Berlin", 52.0, 13.0))
        client.get_station_by_name.assert_called_once()
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM station_cache").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
