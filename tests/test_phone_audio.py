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
PINNED = "AA:AA:AA:AA:AA:AA"


class Params:
    def __init__(self, value):
        self._value = value

    def unpack(self):
        return self._value


class Pump:
    """Records leash timers and runs a bounded number of them. Never calls one inside schedule."""

    def __init__(self):
        self.pending = []
        self.ran = []

    def schedule(self, delay_ms, fn):
        token = len(self.ran) + len(self.pending) + 1
        self.pending.append((delay_ms, fn, token))
        return token

    def pump(self, count=1):
        ran = 0
        while self.pending and ran < count:
            delay, fn, _token = self.pending.pop(0)
            self.ran.append(delay)
            ran += 1
            fn()
        return ran

    def pump_all(self, limit=20):
        steps = 0
        while self.pending and steps < limit:
            self.pump(1)
            steps += 1
        return steps


def guard(wanted=False, still_open=None, drop=None):
    state = {"wanted": wanted, "dropped": [], "log": []}
    pump = Pump()

    def default_open(_device):
        return len(state["dropped"]) < state.get("stubborn", 1)

    def default_drop(device):
        state["dropped"].append(device)

    g = phoneaudio.Guard(
        bus=None, log=state["log"].append,
        is_pinned=lambda address: address == PINNED,
        wanted=lambda: state["wanted"],
        set_wanted=lambda on: state.update(wanted=bool(on)),
        drop=drop or default_drop, schedule=pump.schedule,
        still_open=still_open or default_open)
    g.devices = {PHONE: PINNED, OTHER: "BB:BB:BB:BB:BB:BB"}
    return g, state, pump


class GuardTests(unittest.TestCase):
    def test_speaker_link_is_closed_on_the_next_tick_while_phone_audio_is_off(self):
        g, state, pump = guard(wanted=False)
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(pump.pending[0][0], phoneaudio.FIRST_MS)
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])
        self.assertEqual(pump.ran, [0])
        self.assertEqual(pump.pending, [])

    def test_a_close_that_does_not_stick_is_retried_once_a_second(self):
        g, state, pump = guard(wanted=False)
        state["stubborn"] = 3
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE, PHONE, PHONE])
        self.assertEqual(pump.ran, [0, 1000, 1000])

    def test_it_keeps_closing_past_four_tries(self):
        g, state, pump = guard(wanted=False)
        state["stubborn"] = 99
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        pump.pump(6)
        self.assertEqual(len(state["dropped"]), 6)
        self.assertEqual(pump.ran, [0, 1000, 1000, 1000, 1000, 1000])
        self.assertEqual(pump.pending[0][0], phoneaudio.RECHECK_MS)

    def test_source_sink_and_generic_audio_all_count(self):
        for uuid in (phoneaudio.A2DP_SOURCE_UUID, phoneaudio.A2DP_SINK_UUID, phoneaudio.A2DP_UUID):
            g, state, pump = guard(wanted=False)
            g.transport_added(PHONE + "/sep3/fd0", {"UUID": uuid})
            pump.pump_all()
            self.assertEqual(state["dropped"], [PHONE], uuid)

    def test_a_state_change_on_the_same_transport_arms_again(self):
        g, state, pump = guard(wanted=False)
        path = PHONE + "/sep3/fd0"
        g.transport_added(path, {"UUID": phoneaudio.A2DP_UUID, "Device": PHONE})
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])
        state["dropped"].clear()
        g.transport_changed(path, {"State": "active"})
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])
        state["dropped"].clear()
        g._on_transport(None, None, path, None, None, Params((
            phoneaudio.TRANSPORT_IFACE, {}, ["State"])), None)
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])

    def test_interfaces_added_for_the_pinned_phone_closes_it(self):
        g, state, pump = guard(wanted=False)
        g.devices = {}
        g._on_added(None, None, None, None, None, Params((
            PHONE, {bluez.DEVICE_IFACE: {"Address": PINNED}})), None)
        g._on_added(None, None, None, None, None, Params((PHONE + "/sep1/fd0", {
            phoneaudio.TRANSPORT_IFACE: {"UUID": phoneaudio.A2DP_UUID, "Device": PHONE},
        })), None)
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])

    def test_a_second_signal_does_not_stack_another_timer(self):
        g, _state, pump = guard(wanted=False)
        path = PHONE + "/sep3/fd0"
        props = {"UUID": phoneaudio.A2DP_SOURCE_UUID, "Device": PHONE}
        g.transport_added(path, props)
        g.transport_changed(path, {"State": "pending"})
        g._on_transport(None, None, path, None, None, Params((
            phoneaudio.TRANSPORT_IFACE, {"State": "active"}, [])), None)
        self.assertEqual(len(pump.pending), 1)
        self.assertEqual(pump.pending[0][0], 0)

    def test_a_bluez_error_waits_a_second_instead_of_spinning(self):
        checks = {"n": 0}

        def still_open(_device):
            checks["n"] += 1
            raise bluez.BluetoothError("org.bluez went away")

        def drop(device):
            state["dropped"].append(device)
            raise bluez.BluetoothError("busy")

        g, state, pump = guard(wanted=False, still_open=still_open, drop=drop)
        g.transport_added(PHONE + "/sep3/fd0", {"UUID": phoneaudio.A2DP_UUID, "Device": PHONE})
        pump.pump(1)
        self.assertLessEqual(checks["n"], 4)
        self.assertEqual(len(state["dropped"]), 1)
        self.assertEqual(len(pump.pending), 1)
        self.assertEqual(pump.pending[0][0], 1000)
        pump.pump(2)
        self.assertEqual(pump.ran, [0, 1000, 1000])
        self.assertEqual(pump.pending[0][0], 1000)
        self.assertEqual(len(state["dropped"]), 3)
        self.assertLessEqual(checks["n"], 12)

    def test_a_stuck_bluez_logs_once_not_every_second(self):
        def drop(device):
            raise bluez.BluetoothError("busy")

        g, state, pump = guard(wanted=False, still_open=lambda _d: True, drop=drop)
        g.transport_added(PHONE + "/sep3/fd0", {"UUID": phoneaudio.A2DP_UUID, "Device": PHONE})
        pump.pump(6)
        errors = [line for line in state["log"] if line.startswith("could not")]
        self.assertEqual(len(errors), 1)

    def test_a_failed_lookup_does_not_stop_or_spin(self):
        g, state, pump = guard(wanted=False)
        g.still_open = g._still_open
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        with mock.patch.object(phoneaudio.bluez, "managed_objects", side_effect=bluez.BluetoothError("down")):
            pump.pump(2)
        self.assertEqual(pump.ran, [0, 1000])
        self.assertEqual(len(pump.pending), 1)
        self.assertEqual(pump.pending[0][0], 1000)
        self.assertTrue(state["log"])

    def test_speaker_link_stays_while_phone_audio_is_on(self):
        g, state, pump = guard(wanted=True)
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        self.assertEqual(pump.pending, [])
        self.assertEqual(state["dropped"], [])

    def test_turning_phone_audio_on_stops_the_leash(self):
        g, state, pump = guard(wanted=False)
        state["stubborn"] = 10
        g.transport_added(PHONE + "/sep1/fd0", SINK)
        pump.pump(1)
        state["wanted"] = True
        pump.pump(3)
        self.assertEqual(state["dropped"], [PHONE])
        self.assertEqual(pump.pending, [])

    def test_other_devices_keep_their_audio(self):
        g, state, pump = guard(wanted=False)
        g.transport_added(OTHER + "/sep1/fd0", dict(SINK, Device=OTHER))
        g.transport_changed(OTHER + "/sep1/fd0", {
            "State": "active", "UUID": phoneaudio.A2DP_UUID, "Device": OTHER})
        g._on_added(None, None, None, None, None, Params((OTHER, {
            bluez.DEVICE_IFACE: {"Address": "BB:BB:BB:BB:BB:BB"},
            phoneaudio.TRANSPORT_IFACE: {"UUID": phoneaudio.A2DP_SOURCE_UUID, "Device": OTHER},
        })), None)
        self.assertEqual(pump.pending, [])
        self.assertEqual(state["dropped"], [])

    def test_non_a2dp_transports_are_left_alone(self):
        g, state, pump = guard(wanted=False)
        g.transport_added(PHONE + "/fd1", {"UUID": "0000111e-0000-1000-8000-00805f9b34fb", "Device": PHONE})
        self.assertEqual(pump.pending, [])
        self.assertEqual(state["dropped"], [])

    def test_phone_leaving_turns_phone_audio_off(self):
        g, state, pump = guard(wanted=True)
        g.device_connected(PHONE, False)
        self.assertFalse(state["wanted"])
        g.transport_added(PHONE + "/sep1/fd0", SINK)   # it came back on its own
        pump.pump_all()
        self.assertEqual(state["dropped"], [PHONE])

    def test_other_device_leaving_does_not_touch_phone_audio(self):
        g, state, _pump = guard(wanted=True)
        g.device_connected(OTHER, False)
        self.assertTrue(state["wanted"])

    def test_transports_belong_to_their_device_only(self):
        objects = {
            PHONE + "/sep1/fd0": {phoneaudio.TRANSPORT_IFACE: SINK},
            OTHER + "/sep1/fd0": {phoneaudio.TRANSPORT_IFACE: dict(SINK, Device=OTHER)},
            PHONE + "/sep2/fd1": {phoneaudio.TRANSPORT_IFACE: {"UUID": phoneaudio.A2DP_UUID, "Device": PHONE}},
        }
        self.assertEqual(phoneaudio.transports(objects, PHONE), [
            PHONE + "/sep1/fd0", PHONE + "/sep2/fd1"])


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
