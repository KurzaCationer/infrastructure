"""Unit tests for .github/scripts/hetzner_availability.py."""
from __future__ import annotations

import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import URLError

import hetzner_availability as ha


def make_radar_payload(
    *,
    nbg1_has_cax21: bool = False,
    fsn1_has_cax21: bool = False,
    hel1_has_cax21: bool = False,
    last_updated: str = "2026-12-23T01:45:55.923Z",
) -> dict:
    """Build a minimal SvelteKit devalue payload matching radar.iodev.org/cloud-status/__data.json."""
    table: list = [
        {"status": 1},
        {
            "serverTypes": 2,
            "locations": 3,
            "availability": 4,
            "supported": 5,
            "lastUpdated": 6,
        },
        [7, 8],  # serverTypes
        [9, 10, 11],  # locations
        {"1": 12, "2": 13, "3": 14},  # availability
        {"1": 15, "2": 16, "3": 17},  # supported
        last_updated,  # 6
        {"id": 18, "name": 19},  # 7: cax11
        {"id": 20, "name": 21},  # 8: cax21
        {"id": 22, "name": 23},  # 9: fsn1 (id 1)
        {"id": 24, "name": 25},  # 10: hel1 (id 2)
        {"id": 26, "name": 27},  # 11: nbg1 (id 3)
        [18, *([20] if fsn1_has_cax21 else [])],  # 12: fsn1 avail
        [18, *([20] if hel1_has_cax21 else [])],  # 13: hel1 avail
        [18, *([20] if nbg1_has_cax21 else [])],  # 14: nbg1 avail
        [18, 20],  # 15: fsn1 supported
        [18, 20],  # 16: hel1 supported
        [18, 20],  # 17: nbg1 supported
        45,
        "cax11",
        93,
        "cax21",
        1,
        "fsn1",
        2,
        "hel1",
        3,
        "nbg1",
    ]
    return {
        "type": "data",
        "nodes": [
            {"type": "data", "data": [{"session": 1}, None]},
            {"type": "data", "data": table},
        ],
    }


class HetznerAvailabilityTests(unittest.TestCase):
    def test_parses_all_unavailable(self):
        report = ha.parse_radar_payload(make_radar_payload())
        self.assertFalse(report.any_available)
        self.assertEqual(report.available_locations, ())
        self.assertEqual(report.unavailable_locations, ("nbg1", "fsn1", "hel1"))
        self.assertEqual(report.supported_locations, ("nbg1", "fsn1", "hel1"))
        self.assertEqual(report.last_updated, "2026-12-23T01:45:55.923Z")
        self.assertIn("available=[none]", report.summary())

    def test_parses_partial_and_single_location_availability(self):
        report = ha.parse_radar_payload(make_radar_payload(fsn1_has_cax21=True))
        self.assertTrue(report.any_available)
        self.assertEqual(report.available_locations, ("fsn1",))
        self.assertEqual(report.unavailable_locations, ("nbg1", "hel1"))

        report2 = ha.parse_radar_payload(make_radar_payload(nbg1_has_cax21=True, hel1_has_cax21=True))
        self.assertEqual(report2.available_locations, ("nbg1", "hel1"))
        self.assertEqual(report2.unavailable_locations, ("fsn1",))

    def test_rejects_malformed_or_cyclic_payload(self):
        with self.assertRaises(ha.AvailabilityError):
            ha.parse_radar_payload({"type": "error"})
        with self.assertRaises(ha.AvailabilityError):
            ha.parse_radar_payload({"type": "data", "nodes": [{"type": "data", "data": [{"other": -1}]}]})
        with self.assertRaises(ha.AvailabilityError):
            ha.parse_radar_payload({
                "type": "data",
                "nodes": [{"type": "data", "data": [{"status": 1}, {"serverTypes": 1}]}],
            })
        with self.assertRaises(ha.AvailabilityError):
            ha.parse_radar_payload(make_radar_payload(), server_type="cax99")
        with self.assertRaises(ha.AvailabilityError):
            ha.parse_radar_payload(make_radar_payload(), locations=("nbg1", "unknown1"))

    def test_check_availability_wraps_network_and_json_errors(self):
        with patch.object(ha, "urlopen", side_effect=URLError("dns failure")):
            with self.assertRaisesRegex(ha.AvailabilityError, "Failed to query"):
                ha.check_availability()

        bad_resp = io.BytesIO(b"not-json")
        bad_resp.__enter__ = lambda self: self
        bad_resp.__exit__ = lambda *args: False
        with patch.object(ha, "urlopen", return_value=bad_resp):
            with self.assertRaisesRegex(ha.AvailabilityError, "Invalid JSON"):
                ha.check_availability()

        good_bytes = json.dumps(make_radar_payload(nbg1_has_cax21=True)).encode("utf-8")
        good_resp = io.BytesIO(good_bytes)
        good_resp.__enter__ = lambda self: self
        good_resp.__exit__ = lambda *args: False
        with patch.object(ha, "urlopen", return_value=good_resp):
            report = ha.check_availability()
        self.assertEqual(report.available_locations, ("nbg1",))

    def test_cli_ci_mode_fails_only_on_confirmed_unavailability(self):
        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False),
            patch.object(ha, "check_availability", side_effect=ha.AvailabilityError("timeout")),
        ):
            self.assertEqual(ha.main(["--mode", "ci"]), 0)
            self.assertEqual(ha.main(["--mode", "strict"]), 2)

        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False),
            patch.object(ha, "check_availability", return_value=ha.parse_radar_payload(make_radar_payload())),
        ):
            self.assertEqual(ha.main(["--mode", "ci"]), 1)

        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False),
            patch.object(
                ha,
                "check_availability",
                return_value=ha.parse_radar_payload(make_radar_payload(hel1_has_cax21=True)),
            ),
        ):
            self.assertEqual(ha.main(["--mode", "ci"]), 0)


if __name__ == "__main__":
    unittest.main()
