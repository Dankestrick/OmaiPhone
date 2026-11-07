"""Phone audio: the iPhone plays through the PC only while the user asked for it."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from omaiphone import bluez, phoneaudio  # noqa: E402

PHONE = "/org/bluez/hci0/dev_AA"
OTHER = "/org/bluez/hci0/dev_BB"
SINK = {"UUID": phoneaudio.A2DP_SINK_UUID, "Device": PHONE}


def guard(wanted=False):
    state = {"wanted": wanted, "dropped": [], "log": []}
    g = phoneaudio.Guard(
        bus=None, log=state["log"].append,
        is_pinned=lambda address: address == "AA:AA:AA:AA:AA:AA",
        wanted=lambda: state["wanted"],
        set_wanted=lambda on: state.update(wanted=bool(on)),
        drop=state["dropped"].append, schedule=lambda fn: fn(),
        still_open=lambda device: len(state["dropped"]) < state.get("stubborn", 1))
    g.devices = {PHONE: "AA:AA:AA:AA:AA:AA", OTHER: "BB:BB:BB:BB:BB:BB"}
    return g, state


class GuardTests(unittest.TestCase):
    def test_speaker_link_is_closed_while_phone_audio_is_off(self):
        g, state = guard(wanted=False)
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(state["dropped"], [PHONE])

    def test_a_close_that_does_not_stick_is_retried(self):
        g, state = guard(wanted=False)
        state["stubborn"] = 3
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(state["dropped"], [PHONE, PHONE, PHONE])

    def test_retries_stop_after_a_few_tries(self):
        g, state = guard(wanted=False)
        state["stubborn"] = 99
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(len(state["dropped"]), phoneaudio.CLOSE_TRIES)

    def test_speaker_link_stays_while_phone_audio_is_on(self):
        g, state = guard(wanted=True)
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(state["dropped"], [])

    def test_other_devices_keep_their_audio(self):
        g, state = guard(wanted=False)
        g.transport_added(OTHER + "/sep1/fd0", dict(SINK, Device=OTHER))
        self.assertEqual(state["dropped"], [])

    def test_non_a2dp_transports_are_left_alone(self):
        g, state = guard(wanted=False)
        g.transport_added(PHONE + "/fd1", {"UUID": "0000111e-0000-1000-8000-00805f9b34fb", "Device": PHONE})
        self.assertEqual(state["dropped"], [])

    def test_phone_leaving_turns_phone_audio_off(self):
        g, state = guard(wanted=True)
        g.device_connected(PHONE, False)
        self.assertFalse(state["wanted"])
        g.transport_added(PHONE + "/sep1/fd0", SINK)   # it came back on its own
        self.assertEqual(state["dropped"], [PHONE])

    def test_other_device_leaving_does_not_touch_phone_audio(self):
        g, state = guard(wanted=True)
        g.device_connected(OTHER, False)
        self.assertTrue(state["wanted"])

    def test_transports_belong_to_their_device_only(self):
        objects = {
            PHONE + "/sep1/fd0": {phoneaudio.TRANSPORT_IFACE: SINK},
            OTHER + "/sep1/fd0": {phoneaudio.TRANSPORT_IFACE: dict(SINK, Device=OTHER)},
        }
        self.assertEqual(phoneaudio.transports(objects, PHONE), [PHONE + "/sep1/fd0"])


class FlagTests(unittest.TestCase):
    def test_flag_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "omaiphone", "phone-audio")
            self.assertFalse(phoneaudio.wanted(path))
            phoneaudio.set_wanted(True, path)
            self.assertTrue(phoneaudio.wanted(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            phoneaudio.set_wanted(False, path)
            phoneaudio.set_wanted(False, path)
            self.assertFalse(phoneaudio.wanted(path))


class CliTests(unittest.TestCase):
    def setUp(self):
        from omaiphone import cli
        self.cli = cli
        self.device = {"path": PHONE, "address": "AA:AA:AA:AA:AA:AA", "connected": True}

    def run_cli(self, state, stay=False, fail=False):
        calls = []
        with mock.patch.object(bluez, "system_bus", return_value=None), \
             mock.patch.object(bluez, "find_phone", return_value=self.device), \
             mock.patch.object(self.cli.audio, "stay_disconnected", return_value=stay), \
             mock.patch.object(phoneaudio, "set_wanted", side_effect=lambda on: calls.append(("wanted", on))), \
             mock.patch.object(phoneaudio, "connect",
                               side_effect=(bluez.BluetoothError("refused") if fail else lambda b, d: calls.append("connect"))), \
             mock.patch.object(phoneaudio, "disconnect", side_effect=lambda b, d: calls.append("disconnect")), \
             mock.patch("builtins.print"):
            self.cli.cmd_phone_audio(mock.Mock(state=state))
        return calls

    def test_on_marks_the_wish_before_connecting(self):
        self.assertEqual(self.run_cli("on"), [("wanted", True), "connect"])

    def test_off_clears_the_wish_and_closes_the_link(self):
        self.assertEqual(self.run_cli("off"), [("wanted", False), "disconnect"])

    def test_on_refused_while_disconnect_holds(self):
        with self.assertRaises(self.cli.UserError):
            self.run_cli("on", stay=True)

    def test_failed_connect_clears_the_wish(self):
        calls = []
        with self.assertRaises(bluez.BluetoothError):
            with mock.patch.object(bluez, "system_bus", return_value=None), \
                 mock.patch.object(bluez, "find_phone", return_value=self.device), \
                 mock.patch.object(self.cli.audio, "stay_disconnected", return_value=False), \
                 mock.patch.object(phoneaudio, "set_wanted", side_effect=lambda on: calls.append(on)), \
                 mock.patch.object(phoneaudio, "connect", side_effect=bluez.BluetoothError("refused")):
                self.cli.cmd_phone_audio(mock.Mock(state="on"))
        self.assertEqual(calls, [True, False])


if __name__ == "__main__":
    unittest.main()
