"""A message session obexd closes is noticed, retried, and does not eat a send."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "backend"))
sys.path.insert(0, str(_ROOT / "backend" / "texts"))

import bluetooth
from omaiphone.linkpolicy import Gate

SESSION = "/org/bluez/obex/client/session0"
NEW_SESSION = "/org/bluez/obex/client/session1"


class RecordingGate:
    """Stand-in for the flap ladder. Delay 0, and no 120 s stable wait."""

    def __init__(self, delay=0):
        self._delay = delay
        self._generation = 0
        self.bumps = 0
        self.resets = 0
        self.downs = 0
        self.allow = True
        self.up_token = None

    def load(self):
        return None

    def delay(self):
        return self._delay

    @property
    def generation(self):
        return self._generation

    def allows_auto_connect(self):
        return self.allow

    def bump(self):
        self.bumps += 1

    def mark_up(self):
        return self.up_token

    def mark_down(self):
        self.downs += 1
        return False

    def reset(self):
        self.resets += 1
        self._generation += 1

    def note_stable(self, since):
        return False

    def stable_wait(self):
        return 0


class FakeStore:
    def settings(self):
        return {
            "phoneAddress": "74:D5:E8:00:00:01",
            "phoneName": "iPhone",
            "ownNumber": "",
            "notifyBody": False,
        }

    def unread_count(self):
        return 0


class RelinkTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.session = bluetooth.BluetoothSession(FakeStore(), self.events.append)
        self.session._session_bus = object()
        self.session._map_path = SESSION
        self.session.state = "connected"
        self.live = {SESSION: {}}
        self.reconnects = 0

        async def managed(service, path, bus):
            return dict(self.live)

        async def reconnect():
            self.reconnects += 1
            self.live = {NEW_SESSION: {}}
            self.session._map_path = NEW_SESSION
            self.session.state = "connected"

        self.session._managed = managed
        self.session._safe_reconnect = reconnect
        # The real check reads the user's config. Tests decide the hold.
        self.session._link_held = lambda: False
        # A real gate would wait and would write the runtime file.
        self.session._flap_gate = RecordingGate()

    def _drop(self):
        self.live = {}

    def test_live_session_is_left_alone(self):
        asyncio.run(self.session._collect_live_messages(False))
        self.assertEqual(self.session._map_path, SESSION)
        self.assertEqual(self.session.state, "connected")

    def test_closed_session_is_noticed_and_relinked(self):
        self._drop()

        async def run():
            await self.session._collect_live_messages(False)
            self.assertEqual(self.session._map_path, "")
            self.assertEqual(self.session.state, "phone_nearby")
            await asyncio.gather(*self.session._tasks)

        asyncio.run(run())
        self.assertEqual(self.reconnects, 1)
        self.assertEqual(self.session._map_path, NEW_SESSION)
        self.assertFalse(self.session._relinking)

    def test_send_on_dead_session_relinks_and_sends_once(self):
        sent = []

        async def push(address, body):
            if self.session._map_path == SESSION:
                raise RuntimeError("Method \"PushMessage\" doesn't exist")
            sent.append((self.session._map_path, body))

        self.session._push_text = push
        self._drop()
        asyncio.run(self.session.send("+15551234567", "hi"))
        self.assertEqual(sent, [(NEW_SESSION, "hi")])
        self.assertEqual(self.reconnects, 1)

    def test_send_refused_on_live_session_is_not_retried(self):
        sent = []

        async def push(address, body):
            sent.append(body)
            raise RuntimeError("The phone refused the message.")

        self.session._push_text = push
        with self.assertRaises(RuntimeError):
            asyncio.run(self.session.send("+15551234567", "hi"))
        self.assertEqual(sent, ["hi"])
        self.assertEqual(self.reconnects, 0)

    def test_send_without_session_reconnects_first(self):
        sent = []

        async def push(address, body):
            sent.append(self.session._map_path)

        self.session._push_text = push
        self.session._map_path = ""
        asyncio.run(self.session.send("+15551234567", "hi"))
        self.assertEqual(sent, [NEW_SESSION])

    def test_lost_session_is_removed_so_the_phone_frees_it(self):
        removed = []

        async def remove(path):
            removed.append(path)

        self.session._remove_session = remove
        self._drop()

        async def run():
            await self.session._collect_live_messages(False)
            await asyncio.gather(*self.session._tasks)

        asyncio.run(run())
        self.assertEqual(removed, [SESSION])

    def test_relink_waits_out_a_scan_instead_of_giving_up(self):
        self._drop()

        async def run():
            await self.session._collect_live_messages(False)
            self.session.state = "scanning"
            await asyncio.sleep(0.01)
            self.assertEqual(self.reconnects, 0)
            self.session.state = "not_paired"
            await asyncio.gather(*self.session._tasks)

        asyncio.run(run())
        self.assertEqual(self.reconnects, 1)
        self.assertEqual(self.session._map_path, NEW_SESSION)

    def test_relink_does_not_connect_until_the_hold_clears(self):
        self._drop()
        held = {"on": True}
        self.session._link_held = lambda: held["on"]
        poll = bluetooth._HOLD_POLL
        bluetooth._HOLD_POLL = 0
        try:
            async def run():
                await self.session._collect_live_messages(False)
                for _ in range(5):
                    await asyncio.sleep(0)
                self.assertEqual(self.reconnects, 0)
                self.assertEqual(self.session.state, "phone_nearby")
                self.assertIn("Press Connect", self.session.detail)
                held["on"] = False
                await asyncio.gather(*self.session._tasks)

            asyncio.run(run())
        finally:
            bluetooth._HOLD_POLL = poll
        self.assertEqual(self.reconnects, 1)
        self.assertEqual(self.session._map_path, NEW_SESSION)
        self.assertEqual(self.session._flap_gate.bumps, 0)
        self.assertEqual(self.session._flap_gate.resets, 1)

    def test_send_while_held_does_not_reconnect(self):
        self.session._link_held = lambda: True
        self.session._map_path = ""
        with self.assertRaisesRegex(RuntimeError, "Press Connect"):
            asyncio.run(self.session.send("+15551234567", "hi"))
        self.assertEqual(self.reconnects, 0)

    def test_arm_while_held_waits_instead_of_connecting(self):
        started = []

        async def relink():
            started.append("relink")

        self.session._link_held = lambda: True
        self.session._relink = relink

        async def run():
            self.session._arm_link()
            await asyncio.gather(*self.session._tasks)

        asyncio.run(run())
        self.assertEqual(started, ["relink"])
        self.assertEqual(self.reconnects, 0)
        self.assertIn("Press Connect", self.session.detail)

    def test_arm_when_connect_is_allowed_reconnects(self):
        async def run():
            self.session._arm_link()
            await asyncio.gather(*self.session._tasks)

        asyncio.run(run())
        self.assertEqual(self.reconnects, 1)

    def test_arm_keeps_trying_when_the_first_try_fails(self):
        # After a resume the iPhone often refuses the first MAP session.
        # The link was never up, so no session loss will start the retries.
        self.session._map_path = ""
        self.session.state = "phone_nearby"
        tries = []

        async def reconnect():
            tries.append(1)
            if len(tries) == 1:
                return   # refused: _connect_saved shows the error and returns
            self.session._map_path = NEW_SESSION
            self.session.state = "connected"

        self.session._safe_reconnect = reconnect

        async def run():
            self.session._arm_link()
            while self.session._tasks:
                await asyncio.gather(*list(self.session._tasks))

        asyncio.run(run())
        self.assertEqual(len(tries), 2)
        self.assertEqual(self.session._map_path, NEW_SESSION)
        self.assertEqual(self.session._flap_gate.bumps, 0)
        self.assertFalse(self.session._relinking)

    def test_arm_does_not_retry_once_the_bond_is_gone(self):
        self.session._map_path = ""
        tries = []

        async def reconnect():
            tries.append(1)
            self.session.state = "not_paired"

        self.session._safe_reconnect = reconnect

        async def run():
            self.session._arm_link()
            while self.session._tasks:
                await asyncio.gather(*list(self.session._tasks))

        asyncio.run(run())
        self.assertEqual(len(tries), 1)
        self.assertFalse(self.session._relinking)


def _sleeps_before(marker, timeline):
    groups = []
    current = []
    for kind, value in timeline:
        if kind == "sleep":
            current.append(value)
        elif kind == marker:
            groups.append(current)
            current = []
    return groups


class GateRelinkTests(unittest.TestCase):
    """The texts retry loop waits on the real flap ladder, and nowhere else."""

    def setUp(self):
        self.timeline = []
        self.session = bluetooth.BluetoothSession(FakeStore(), lambda event: None)
        self.session._session_bus = object()
        self.session._map_path = SESSION
        self.session.state = "connected"
        self.session._link_held = lambda: False
        self.calls = []

        async def phones():
            return [{
                "address": "74:D5:E8:00:00:01",
                "name": "iPhone",
                "paired": True,
                "connected": False,
            }]

        calls = self.calls
        timeline = self.timeline

        class Dev:
            async def get_connected(self):
                return False

            async def call_connect(self):
                calls.append("device-connect")
                timeline.append(("device-connect", ""))

            async def call_connect_profile(self, uuid):
                calls.append(("profile", uuid))
                timeline.append(("profile", uuid))

        async def device(_address):
            return Dev()

        async def remove(_path):
            return None

        self.session._phone_dicts = phones
        self.session._device = device
        self.session._remove_session = remove
        self._open_every_time = True

        async def open_profiles(address, announce):
            calls.append(("profiles", address))
            timeline.append(("profiles", address))
            if self._open_every_time or timeline.count(("profiles", address)) >= 2:
                self.session._map_path = NEW_SESSION

        self.session._open_profiles = open_profiles

    async def _settle(self):
        for _ in range(8):
            pending = [task for task in list(self.session._tasks) if not task.done()]
            if not pending:
                return
            await asyncio.gather(*pending)

    def _run(self, folder, stay, body, on_sleep=None):
        path = os.path.join(folder, "reconnect-gate")
        gate = Gate(path, stay_disconnected=stay)
        self.session._flap_gate = gate
        original = bluetooth.asyncio.sleep
        poll = bluetooth._HOLD_POLL

        async def fake(seconds):
            self.timeline.append(("sleep", seconds))
            if on_sleep is not None:
                on_sleep(seconds)
            await original(0)

        bluetooth.asyncio.sleep = fake
        bluetooth._HOLD_POLL = 0
        try:
            asyncio.run(body(gate, path))
        finally:
            bluetooth.asyncio.sleep = original
            bluetooth._HOLD_POLL = poll
        return gate

    def test_relink_waits_for_the_gate_and_never_connects_the_whole_device(self):
        hfp = "0000111f-0000-1000-8000-00805f9b34fb"

        def body(_gate, _path):
            async def run():
                self.session._on_link_lost()
                await self._settle()

            return run()

        with tempfile.TemporaryDirectory() as folder:
            self._run(folder, lambda: False, body)
        self.assertNotIn("device-connect", self.calls)
        self.assertEqual(_sleeps_before("profile", self.timeline), [[1, 1, 1]])
        self.assertEqual(self.calls, [
            ("profile", hfp),
            ("profiles", "74:D5:E8:00:00:01"),
        ])

    def test_panel_connect_during_the_wait_connects_without_the_rest(self):
        fired = {"n": 0}

        def on_sleep(_seconds):
            # The panel's Connect writes a new generation during the first slice.
            fired["n"] += 1
            if fired["n"] == 1:
                Gate(self._gate_path, stay_disconnected=lambda: False).reset()

        def body(_gate, _path):
            async def run():
                self.session._on_link_lost()
                await self._settle()

            return run()

        with tempfile.TemporaryDirectory() as folder:
            self._gate_path = os.path.join(folder, "reconnect-gate")
            gate = self._run(folder, lambda: False, body, on_sleep=on_sleep)
            self.assertEqual(_sleeps_before("profile", self.timeline), [[1]])
            self.assertNotIn("device-connect", self.calls)
            seen = Gate(self._gate_path, stay_disconnected=lambda: False)
            self.assertEqual(seen.generation, gate.generation)
            self.assertGreaterEqual(seen.generation, 2)
            self.assertEqual(seen.delay(), 3)

    def test_a_failed_try_bumps_and_the_next_wait_is_longer(self):
        self._open_every_time = False

        def body(_gate, _path):
            async def run():
                self.session._on_link_lost()
                await self._settle()

            return run()

        with tempfile.TemporaryDirectory() as folder:
            self._run(folder, lambda: False, body)
        self.assertEqual(_sleeps_before("profile", self.timeline), [[1, 1, 1], [1, 1, 1, 1, 1, 1]])
        self.assertNotIn("device-connect", self.calls)
        self.assertEqual(len([item for item in self.calls if item[0] == "profile"]), 2)

    def test_hold_never_bumps_and_clearing_it_resets_then_connects(self):
        stay = {"on": True}
        # The old hold flag says the link is allowed. Only the gate says no,
        # which is what a restart would still have saved.
        self.session._link_held = lambda: False

        def body(gate, _path):
            async def run():
                gate.bump()
                gate.bump()
                self.assertEqual(gate.delay(), 12)
                self.session._on_link_lost()
                self.assertEqual(gate.delay(), 12)
                for _ in range(4):
                    await asyncio.sleep(0)
                self.assertNotIn("profile", [kind for kind, _value in self.timeline])
                self.assertEqual(gate.delay(), 12)
                stay["on"] = False
                await self._settle()

            return run()

        with tempfile.TemporaryDirectory() as folder:
            gate = self._run(folder, lambda: stay["on"], body)
            groups = _sleeps_before("profile", self.timeline)
            self.assertEqual(len(groups), 1)
            self.assertTrue(all(value == 0 for value in groups[0]))
            self.assertIn(("profile", "0000111f-0000-1000-8000-00805f9b34fb"), self.calls)
            self.assertEqual(gate.delay(), 3)
            self.assertGreaterEqual(gate.generation, 1)
            self.assertNotIn("device-connect", self.calls)

    def test_a_short_link_lengthens_the_next_automatic_try(self):
        def body(gate, _path):
            async def run():
                self.session._on_link_lost()
                await self._settle()
                self.assertEqual(gate.delay(), 3)
                self.session._map_path = NEW_SESSION
                self.timeline.clear()
                self.calls.clear()
                self.session._on_link_lost()
                await self._settle()

            return run()

        with tempfile.TemporaryDirectory() as folder:
            gate = self._run(folder, lambda: False, body)
            self.assertEqual(_sleeps_before("profile", self.timeline), [[1, 1, 1, 1, 1, 1]])
            self.assertEqual(gate.delay(), 6)
            self.assertNotIn("device-connect", self.calls)


class ConnectSavedTests(unittest.TestCase):
    def _session(self):
        session = bluetooth.BluetoothSession(FakeStore(), lambda event: None)

        async def phones():
            # These tests are a paired phone. A missing bond is covered in test_pairing.
            return [{
                "address": "74:D5:E8:00:00:01",
                "name": "iPhone",
                "paired": True,
                "connected": False,
            }]

        session._phone_dicts = phones
        return session

    def test_held_never_asks_bluez_to_connect(self):
        session = self._session()
        session._link_held = lambda: True
        called = []

        async def device(address):
            called.append(address)

        session._device = device
        asyncio.run(session._connect_saved())
        self.assertEqual(called, [])
        self.assertEqual(session.state, "phone_nearby")
        self.assertIn("Press Connect", session.detail)

    def test_not_held_connects_a_down_radio_then_opens_messages(self):
        session = self._session()
        session._link_held = lambda: False
        calls = []

        class Dev:
            async def get_connected(self):
                return False

            async def call_connect(self):
                calls.append("connect-everything")

            async def call_connect_profile(self, uuid):
                calls.append(("connect-profile", uuid))

        async def device(address):
            calls.append(address)
            return Dev()

        async def open_profiles(address, announce):
            calls.append(("profiles", address, announce))

        session._device = device
        session._open_profiles = open_profiles
        asyncio.run(session._connect_saved())
        self.assertEqual(calls, [
            "74:D5:E8:00:00:01",
            ("connect-profile", "0000111f-0000-1000-8000-00805f9b34fb"),
            ("profiles", "74:D5:E8:00:00:01", False),
        ])

    def test_connect_already_in_progress_still_opens_messages(self):
        session = self._session()
        session._link_held = lambda: False
        calls = []

        class Dev:
            async def get_connected(self):
                return False

            async def call_connect_profile(self, uuid):
                raise RuntimeError("Operation already in progress")

        async def device(address):
            return Dev()

        async def open_profiles(address, announce):
            calls.append(address)

        session._device = device
        session._open_profiles = open_profiles
        asyncio.run(session._connect_saved())
        self.assertEqual(calls, ["74:D5:E8:00:00:01"])

    def test_reset_while_held_does_not_touch_the_radio(self):
        session = self._session()
        session._link_held = lambda: True
        called = []

        async def device(address):
            called.append(address)

        session._device = device
        asyncio.run(session._reset_phone_link("74:D5:E8:00:00:01"))
        self.assertEqual(called, [])


class BoundedBusTests(unittest.TestCase):
    def test_a_call_with_no_reply_gives_up(self):
        class Msg:
            member = "ListMessages"

        async def never(self, msg):
            await asyncio.Event().wait()

        original = bluetooth.MessageBus.call
        timeout = bluetooth._DBUS_TIMEOUT
        bluetooth.MessageBus.call = never
        bluetooth._DBUS_TIMEOUT = 0.01
        try:
            bus = bluetooth._BoundedBus.__new__(bluetooth._BoundedBus)
            with self.assertRaisesRegex(RuntimeError, "did not answer in time"):
                asyncio.run(bus.call(Msg()))
        finally:
            bluetooth.MessageBus.call = original
            bluetooth._DBUS_TIMEOUT = timeout

    def test_pairing_waits_longer_than_the_phone_prompt(self):
        self.assertGreater(bluetooth._DBUS_SLOW_TIMEOUTS["Pair"], 90)


if __name__ == "__main__":
    unittest.main()
