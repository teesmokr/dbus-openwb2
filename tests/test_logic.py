"""Tests fuer die reine Treiber-Logik (Status, Ladesitzung)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from openwb_logic import ANY_MODE_TO_MODE, Session, status_code, truthy  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class StatusTest(unittest.TestCase):
    def test_status_codes(self):
        self.assertEqual(status_code(0, 0, "stop"), 0)
        self.assertEqual(status_code(0, 1, "instant_charging"), 0)
        self.assertEqual(status_code(1, 0, "stop"), 1)
        self.assertEqual(status_code(1, 1, "pv_charging"), 2)
        self.assertEqual(status_code(1, 0, "pv_charging"), 4)
        self.assertEqual(status_code(1, 0, "eco"), 4)

    def test_mode_map_covers_both_vocabularies(self):
        self.assertEqual(ANY_MODE_TO_MODE["pv_charging"], ANY_MODE_TO_MODE["pv"])
        self.assertEqual(ANY_MODE_TO_MODE["instant_charging"], ANY_MODE_TO_MODE["instant"])
        self.assertEqual(ANY_MODE_TO_MODE["scheduled_charging"], ANY_MODE_TO_MODE["target"])

    def test_truthy(self):
        for v in (True, 1, 1.0, "1", "true", "True", b"true", b"1", "on"):
            self.assertTrue(truthy(v), v)
        for v in (False, 0, "0", "false", b"false", b"0", "", None):
            self.assertFalse(truthy(v), v)


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.s = Session(clock=self.clock)

    def test_unplugged_has_no_session(self):
        self.assertEqual(self.s.update(0, 0, 5000.0), (None, None))

    def test_time_does_not_run_while_only_plugged(self):
        # Issue #1: angesteckt, openWB auf "Stop" -> Ladezeit darf nicht laufen
        self.assertEqual(self.s.update(1, 0, 727000.0), (0.0, 0))
        self.clock.t += 600
        self.assertEqual(self.s.update(1, 0, 727000.0), (0.0, 0))

    def test_time_counts_only_while_charging_and_survives_pauses(self):
        self.s.update(1, 0, 1000.0)
        self.clock.t += 10
        self.s.update(1, 1, 1000.0)              # Laden beginnt
        self.clock.t += 30
        self.assertEqual(self.s.update(1, 1, 2500.0), (1.5, 30))
        self.assertEqual(self.s.update(1, 0, 2500.0), (1.5, 30))   # Pause
        self.clock.t += 70
        self.assertEqual(self.s.update(1, 0, 2500.0), (1.5, 30))   # bleibt stehen
        self.s.update(1, 1, 2500.0)              # weiter
        self.clock.t += 30
        self.assertEqual(self.s.update(1, 1, 3000.0), (2.0, 60))

    def test_unplug_resets(self):
        self.s.update(1, 1, 1000.0)
        self.clock.t += 50
        self.s.update(1, 1, 2000.0)
        self.assertEqual(self.s.update(0, 0, 2000.0), (None, None))
        self.assertEqual(self.s.update(1, 0, 2000.0), (0.0, 0))

    def test_counter_reset_never_gives_negative_energy(self):
        self.s.update(1, 1, 5000.0)
        self.assertEqual(self.s.update(1, 1, 100.0)[0], 0.0)


if __name__ == "__main__":
    unittest.main()
