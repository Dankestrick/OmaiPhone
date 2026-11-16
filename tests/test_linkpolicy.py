"""The flap ladder: wait longer after a short link, and remember it across a restart."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from omaiphone.linkpolicy import DELAYS, STABLE_S, Gate  # noqa: E402


def gate(path, clock, stay=None):
    return Gate(path, now=lambda: clock["t"], stay_disconnected=stay or (lambda: False))


class GateTests(unittest.TestCase):
    def test_the_ladder_is_the_one_we_agreed(self):
        self.assertEqual(DELAYS, (3, 6, 12, 24, 48, 120))
        self.assertEqual(STABLE_S, 120)

    def test_failures_climb_and_then_stay_at_120(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            item = gate(path, clock)
            seen = []
            for _ in range(8):
                seen.append(item.delay())
                item.bump()
            self.assertEqual(seen, [3, 6, 12, 24, 48, 120, 120, 120])

    def test_the_next_delay_is_private_and_survives_a_new_process(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            item = gate(path, clock)
            item.bump()
            item.bump()
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as handle:
                saved = json.loads(handle.read())
            self.assertEqual(saved["index"], 2)
            self.assertEqual(saved["generation"], 0)
            fresh = gate(path, clock)
            self.assertEqual(fresh.delay(), 12)

    def test_a_short_link_advances_and_a_stable_one_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 5000.0}
            item = gate(path, clock)
            since = item.mark_up()
            clock["t"] += 119
            self.assertTrue(item.mark_down())
            self.assertEqual(item.delay(), 6)

            item = gate(path, clock)
            item.bump()
            self.assertEqual(item.delay(), 12)
            since = item.mark_up()
            clock["t"] += 120
            self.assertFalse(item.mark_down())
            self.assertEqual(item.delay(), 12)
            self.assertIsNotNone(since)

    def test_120_seconds_up_resets_the_ladder(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 8000.0}
            item = gate(path, clock)
            item.bump()
            item.bump()
            since = item.mark_up()
            clock["t"] += 119
            self.assertFalse(item.note_stable(since))
            self.assertEqual(item.delay(), 12)
            clock["t"] += 1
            self.assertTrue(item.note_stable(since))
            self.assertEqual(item.delay(), 3)
            self.assertEqual(gate(path, clock).delay(), 3)
            self.assertFalse(item.note_stable(since + 1))

    def test_disconnect_does_not_advance_the_ladder(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            held = {"on": False}
            item = gate(path, clock, stay=lambda: held["on"])
            item.bump()
            held["on"] = True
            self.assertFalse(item.allows_auto_connect())
            item.mark_up()
            clock["t"] += 5
            self.assertFalse(item.mark_down())
            self.assertEqual(item.delay(), 6)
            self.assertFalse(item.mark_down())
            self.assertEqual(item.delay(), 6)

    def test_connect_resets_and_another_instance_sees_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            item = gate(path, clock)
            item.bump()
            item.bump()
            item.reset()
            self.assertEqual(item.delay(), 3)
            self.assertEqual(item.generation, 1)
            self.assertEqual(gate(path, clock).generation, 1)
            self.assertEqual(gate(path, clock).delay(), 3)
            item.reset()
            self.assertEqual(gate(path, clock).generation, 2)

    def test_a_stale_bump_cannot_undo_connect(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            stale = gate(path, clock)
            stale.bump()
            stale.bump()
            stale.bump()
            self.assertEqual(stale.delay(), 24)
            stale.load()
            fresh = gate(path, clock)
            fresh.reset()
            stale._advance()
            stale._save()
            again = gate(path, clock)
            self.assertEqual(again.generation, 1)
            self.assertEqual(again.delay(), 3)

    def test_a_broken_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "reconnect-gate")
            clock = {"t": 1000.0}
            for text in ("{", "[]", json.dumps({"index": "no", "generation": "no", "upSince": "no"})):
                with open(path, "w") as handle:
                    handle.write(text)
                item = gate(path, clock)
                self.assertEqual(item.delay(), 3)
                self.assertEqual(item.generation, 0)
            with open(path, "w") as handle:
                handle.write(json.dumps({"index": 99, "generation": 4, "upSince": None}))
            item = gate(path, clock)
            self.assertEqual(item.delay(), 120)
            self.assertEqual(item.generation, 4)
            with open(path, "w") as handle:
                handle.write(json.dumps({"index": -3, "generation": 1, "upSince": "later"}))
            item = gate(path, clock)
            self.assertEqual(item.delay(), 3)
            self.assertEqual(item.generation, 1)


if __name__ == "__main__":
    unittest.main()
