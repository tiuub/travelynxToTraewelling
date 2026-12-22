import json
import unittest

from app.main import build_trip_payload


class TripPayloadTests(unittest.TestCase):
    def build_payload(self, journey):
        return build_trip_payload(
            journey, "origin", "destination", None, None, None, None,
            None, "regional", [],
        )

    def test_journey_number_is_a_json_number(self):
        for value, expected in (("1234", 1234), (1234, 1234), ("0012", 12), ("1.5", 1.5)):
            with self.subTest(value=value):
                payload = self.build_payload({"no": value})
                number = json.loads(json.dumps(payload))["journeyNumber"]
                self.assertEqual(number, expected)
                self.assertIs(type(number), type(expected))

    def test_invalid_or_missing_journey_number_is_omitted(self):
        for value in ("S123", "", None, True, 0, -1, "NaN", "Infinity", "1e9999", "1_2"):
            with self.subTest(value=value):
                payload = self.build_payload({"no": value, "type": "S"})
                self.assertNotIn("journeyNumber", payload)
        self.assertNotIn("journeyNumber", self.build_payload({}))

    def test_line_name_retains_original_number(self):
        payload = self.build_payload({"no": "S123", "type": "S"})
        self.assertEqual(payload["lineName"], "S S123")


if __name__ == "__main__":
    unittest.main()
