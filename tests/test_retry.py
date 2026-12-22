import unittest
from unittest.mock import Mock, patch

import requests

from app.main import TraewellingClient, TraewellingRequestError, UserConfig
from app.retry import retry_after_timestamp


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.client = TraewellingClient(1, 3, "", "")
        self.user = UserConfig("Alice", "alice", "password", "token", True, None, None, 0, 0)

    def test_server_errors_are_not_retried(self):
        response = Mock(status_code=500, text="error")
        with patch("app.main.requests.post", return_value=response) as post, \
             patch("app.main.time.sleep") as sleep:
            with self.assertRaises(TraewellingRequestError):
                self.client.create_trip(self.user, {})
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    def test_connection_errors_are_retried_but_bounded(self):
        with patch("app.main.requests.post", side_effect=requests.ConnectionError("offline")) as post, \
             patch("app.main.time.sleep") as sleep:
            with self.assertRaises(requests.ConnectionError):
                self.client.create_trip(self.user, {})
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_429_waits_and_retries_or_defers_long_wait(self):
        limited = Mock(status_code=429, text="slow down", headers={"Retry-After": "3"})
        success = Mock(status_code=200, text='{"id": 123}')
        success.json.return_value = {"id": 123}
        with patch("app.main.requests.post", side_effect=[limited, success]) as post, \
             patch("app.main.time.time", return_value=1000), \
             patch("app.main.time.sleep") as sleep:
            self.assertEqual(self.client.create_trip(self.user, {}), 123)
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(3)

        limited.headers = {"Retry-After": "3600"}
        with patch("app.main.requests.post", return_value=limited) as post, \
             patch("app.main.time.time", return_value=1000), \
             patch("app.main.time.sleep") as sleep:
            with self.assertRaises(TraewellingRequestError) as error:
                self.client.create_trip(self.user, {})
        self.assertEqual(error.exception.retry_not_before, 4600)
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    def test_retry_after_accepts_http_date_and_invalid_header_uses_backoff(self):
        self.assertEqual(retry_after_timestamp("Thu, 01 Jan 1970 00:01:40 GMT", 50, 2), 100)
        self.assertEqual(retry_after_timestamp("invalid", 50, 2), 52)

    def test_station_and_operator_rate_limits_do_not_trigger_fallback_requests(self):
        limited = Mock(status_code=429, text="slow down", headers={"Retry-After": "3600"})
        self.client.operators_url = "https://example.test/operators"
        lookups = (
            lambda: self.client._search_stations_by_name(self.user, "Berlin"),
            lambda: self.client._search_stations_by_bbox(self.user, 52.0, 13.0),
            lambda: self.client.search_operators(self.user, "Rail Co"),
            lambda: self.client.get_operators(self.user),
        )
        for lookup in lookups:
            with self.subTest(lookup=lookup), \
                 patch("app.main.requests.get", return_value=limited) as get, \
                 patch("app.main.time.time", return_value=1000):
                with self.assertRaises(TraewellingRequestError) as error:
                    lookup()
                self.assertEqual(error.exception.retry_not_before, 4600)
                self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
