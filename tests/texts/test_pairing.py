"""Pairing only accepts the phone being paired, with a code, and never saves a stranger's phone."""

import asyncio
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "texts"))

import bluetooth
from dbus_next.errors import DBusError

PHONE = "/org/bluez/hci0/dev_AA_AA_AA_AA_AA_AA"
STRANGER = "/org/bluez/hci0/dev_BB_BB_BB_BB_BB_BB"


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.codes = []
        self.agent = bluetooth.PairAgent(self.codes.append)
        self.agent.expect(PHONE)

    def test_just_works_is_rejected(self):
        with self.assertRaises(DBusError):
            asyncio.run(self.agent.RequestAuthorization.__wrapped__(self.agent, PHONE))

    def test_code_from_another_device_is_rejected(self):
        with self.assertRaises(DBusError):
            asyncio.run(self.agent.RequestConfirmation.__wrapped__(self.agent, STRANGER, 123456))
        self.assertEqual(self.codes, [])

    def test_services_only_for_the_phone_being_paired(self):
        self.agent.AuthorizeService.__wrapped__(self.agent, PHONE, "uuid")
        with self.assertRaises(DBusError):
            self.agent.AuthorizeService.__wrapped__(self.agent, STRANGER, "uuid")
        self.agent.expect(None)
        with self.assertRaises(DBusError):
            self.agent.AuthorizeService.__wrapped__(self.agent, PHONE, "uuid")


class FakeStore:
    def __init__(self, address="", name=""):
        self.address = address
        self.name = name

    def settings(self):
        return {
            "phoneAddress": self.address,
            "phoneName": self.name,
            "ownNumber": "",
            "notifyBody": False,
        }

    def set_phone(self, address, name):
        self.address = address
        self.name = name

    def unread_count(self):
        return 0


class AdoptTests(unittest.TestCase):
    def adopt(self, devices, saved=""):
        store = FakeStore(saved, "Saved iPhone")
        session = bluetooth.BluetoothSession(store, lambda event: None)

        async def phones():
            return devices
        session._phone_dicts = phones
        found = asyncio.run(session._adopt_paired_iphone())
        return found, store.address, session.state

    def test_unpaired_phone_nearby_is_not_saved(self):
        found, saved, state = self.adopt([{"address": "BB", "name": "iPhone", "paired": False, "connected": False}])
        self.assertTrue(found)
        self.assertEqual(saved, "")
        self.assertEqual(state, "not_paired")

    def test_paired_phone_is_saved(self):
        found, saved, state = self.adopt([
            {"address": "BB", "name": "iPhone", "paired": False, "connected": True},
            {"address": "AA", "name": "My iPhone", "paired": True, "connected": False},
        ])
        self.assertEqual(saved, "AA")
        self.assertEqual(state, "phone_nearby")

    def test_saved_address_without_a_bond_stays_unpaired(self):
        # Forgotten on the phone, still listed, plus some other paired phone.
        found, saved, state = self.adopt([
            {"address": "AA", "name": "iPhone", "paired": False, "connected": False},
            {"address": "BB", "name": "Other", "paired": True, "connected": True},
        ], saved="AA")
        self.assertTrue(found)
        self.assertEqual(saved, "AA")
        self.assertEqual(state, "not_paired")

    def test_missing_device_keeps_the_saved_address(self):
        found, saved, state = self.adopt([], saved="AA")
        self.assertFalse(found)
        self.assertEqual(saved, "AA")
        self.assertEqual(state, "not_paired")


class BondTests(unittest.TestCase):
    def test_saved_bond_missing_ignores_an_unpaired_match(self):
        devices = [{"address": "aa", "paired": False}, {"address": "BB", "paired": True}]
        self.assertTrue(bluetooth.saved_bond_missing("AA", devices))
        self.assertFalse(bluetooth.saved_bond_missing("bb", devices))
        self.assertFalse(bluetooth.saved_bond_missing("", devices))

    def test_reconnect_does_not_connect_when_the_bond_is_gone(self):
        store = FakeStore("AA", "iPhone")
        events = []
        session = bluetooth.BluetoothSession(store, events.append)
        session._link_held = lambda: False
        connected = []

        async def phones():
            return [{"address": "AA", "name": "iPhone", "paired": False, "connected": False}]

        async def device(address):
            connected.append(address)
            raise AssertionError("should not look up a device")

        session._phone_dicts = phones
        session._device = device
        asyncio.run(session._connect_saved())
        self.assertEqual(connected, [])
        self.assertEqual(session.state, "not_paired")
        self.assertEqual(store.address, "AA")
        self.assertEqual(events[-1]["status"]["state"], "not_paired")
        self.assertEqual(events[-1]["status"]["phoneAddress"], "AA")

    def test_arm_does_not_reconnect_without_a_bond(self):
        session = bluetooth.BluetoothSession(FakeStore("AA", "iPhone"), lambda event: None)
        session.state = "not_paired"
        called = []

        async def reconnect():
            called.append(1)

        session._safe_reconnect = reconnect
        session._arm_link()
        self.assertEqual(called, [])

    def test_finish_scan_with_a_saved_address_is_not_paired(self):
        session = bluetooth.BluetoothSession(FakeStore("AA", "iPhone"), lambda event: None)
        session.state = "scanning"
        session._devices = [{"address": "AA", "paired": False}]
        session._finish_scan(True)
        self.assertEqual(session.state, "not_paired")
        self.assertEqual(session.store.address, "AA")


class PairResultTests(unittest.TestCase):
    def test_connection_unsuccessful_leaves_pairing_and_keeps_the_address(self):
        store = FakeStore("AA", "iPhone")
        events = []
        session = bluetooth.BluetoothSession(store, events.append)
        session.state = "pairing"
        session._pairing_failed(RuntimeError("Connection Unsuccessful"))
        self.assertEqual(session.state, "not_paired")
        self.assertEqual(store.address, "AA")
        self.assertEqual(events[0]["event"], "error")
        self.assertEqual(events[0]["message"], "Connection Unsuccessful")
        self.assertEqual(events[1]["status"]["state"], "not_paired")
        self.assertNotEqual(events[1]["status"]["state"], "pairing")

    def test_show_code_names_the_phone_and_does_not_log_the_code(self):
        events = []
        session = bluetooth.BluetoothSession(FakeStore("AA", "Dank iPhone"), events.append)
        session._pairing_name = "Dank iPhone"
        buf = io.StringIO()
        with redirect_stderr(buf):
            session._show_code("123456")
        self.assertNotIn("123456", buf.getvalue())
        self.assertEqual(events[0]["event"], "pair-code")
        self.assertEqual(events[0]["code"], "123456")
        self.assertEqual(events[0]["name"], "Dank iPhone")
        self.assertEqual(session.state, "pairing")

    def test_adapter_class_refusal_is_logged_once_and_pairing_can_continue(self):
        bluetooth._class_refused = False

        class Result:
            returncode = 1
            stdout = ""
            stderr = "Permission Denied (status 0x14)"

        with patch("bluetooth.subprocess.run", return_value=Result()):
            buf = io.StringIO()
            with redirect_stderr(buf):
                first = bluetooth._set_adapter_class(4, 8)
                second = bluetooth._set_adapter_class(4, 8)
        bluetooth._class_refused = False
        log = buf.getvalue()
        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(log.count("Permission Denied"), 1)
        self.assertIn("adapter class change refused", log)
        self.assertNotIn("Root is not required", bluetooth._set_adapter_class.__doc__ or "")
        body = bluetooth._set_adapter_class.__doc__ or ""
        self.assertNotIn("sudo", body)


if __name__ == "__main__":
    unittest.main()
