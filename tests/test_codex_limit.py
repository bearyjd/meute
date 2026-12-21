import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from codex_limit import reservations
from manifest import ManifestError, merged_policy


class CodexLimitTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.path = Path(home.name) / "codex-runs"
        self.policy = {"weekly_codex_runs": 1, "week_reset": "sun 15:00 America/New_York"}

    def test_independent_policy(self):
        self.assertIsNone(merged_policy({})["weekly_codex_runs"])
        for ceiling in ({"weekly_cost_usd": 2}, {"weekly_runs": 5}):
            policy = merged_policy({"policy": {**ceiling, "weekly_codex_runs": 0}})
            self.assertEqual(reservations(self.path, policy), (0, False))
            self.assertFalse(self.path.exists())
        for invalid in (-1, True, False, 1.5, "2", 2**31):
            with self.subTest(invalid=invalid), self.assertRaises(ManifestError):
                merged_policy({"policy": {"weekly_codex_runs": invalid}})

    def test_runner_clock_sets_both_window_and_record(self):
        with patch.dict(os.environ, MEUTE_NOW="1700000000"):
            self.assertEqual(reservations(self.path, self.policy, True), (1, True))
            self.assertEqual(self.path.read_text(), "1700000000\n")
        with patch.dict(os.environ, MEUTE_NOW="1700604800"):
            self.assertEqual(reservations(self.path, self.policy), (0, True))

    def test_reset_and_no_refunds(self):
        # 15:00 New York after the spring transition is 19:00 UTC.
        reset = int(datetime.datetime.fromisoformat("2026-03-08T19:00:00+00:00").timestamp())
        self.assertEqual(reservations(self.path, self.policy, now=reset-3), (0, True))
        self.assertFalse(self.path.exists())
        self.assertEqual(reservations(self.path, self.policy, True, reset-2), (1, True))
        self.assertEqual(reservations(self.path, self.policy, True, reset-1), (1, False))
        self.assertEqual(reservations(self.path, self.policy, True, reset), (1, True))
        self.assertEqual(len(self.path.read_text().splitlines()), 2)

    def test_failed_sync_refuses_dispatch_and_counts_written_row(self):
        with patch("os.fsync", side_effect=OSError), self.assertRaises(OSError):
            reservations(self.path, self.policy, True)
        self.assertEqual(reservations(self.path, self.policy), (1, False))

    def test_bad_state_is_not_free_capacity(self):
        for row in (b"invalid\n", b"123", b"9999999999\n"):
            self.path.write_bytes(row)
            with self.assertRaises(ValueError):
                reservations(self.path, self.policy, True)
            self.assertEqual(self.path.read_bytes(), row)
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaises(ValueError):
            reservations(self.path, self.policy)
        self.path.unlink()
        self.path.symlink_to("missing")
        with self.assertRaises(OSError):
            reservations(self.path, self.policy, True)
