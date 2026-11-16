"""Phone audio: the iPhone may play its sound through this PC only when asked.

PipeWire offers every Bluetooth device an A2DP speaker. An iPhone switches its
sound to the newest speaker, so with that offer open it kept pulling music and
videos off the user's headset whenever the PC came back in range. This module
keeps the speaker link closed unless the user turned Phone audio on, and turns
it off again when the phone leaves, on Disconnect, and when the service starts.

The wish lives in the runtime folder, so it never outlives the login session.
"""

import os

from gi.repository import Gio, GLib

from . import bluez
from .audio import write_private
from .notifications import RUNTIME_DIR

A2DP_SOURCE_UUID = "0000110a-0000-1000-8000-00805f9b34fb"   # the phone's side
A2DP_SINK_UUID = "0000110b-0000-1000-8000-00805f9b34fb"     # this PC's side
A2DP_UUID = "0000110d-0000-1000-8000-00805f9b34fb"          # Advanced Audio
A2DP_UUIDS = (A2DP_SOURCE_UUID, A2DP_SINK_UUID, A2DP_UUID)
TRANSPORT_IFACE = "org.bluez.MediaTransport1"
FLAG_FILE = os.path.join(RUNTIME_DIR, "phone-audio")
# First close on the next main-loop turn, then once a second while the
# transport is still there. One timer only: a burst of signals must not
# stack closes, and a BlueZ error must not tighten this into a spin.
FIRST_MS = 0
RECHECK_MS = 1000


def wanted(path=FLAG_FILE):
    return os.path.exists(path)


def set_wanted(on, path=FLAG_FILE):
    if on:
        write_private(path, "on\n")
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def is_a2dp(props):
    return str(props.get("UUID", "")).lower() in A2DP_UUIDS


def transports(objects, device_path):
    """A2DP transport paths that belong to one device."""
    found = []
    for path, ifaces in objects.items():
        props = ifaces.get(TRANSPORT_IFACE)
        if props is None or not is_a2dp(props):
            continue
        if str(props.get("Device", "")) == device_path or path.startswith(device_path + "/"):
            found.append(path)
    return sorted(found)


def playing(bus, device):
    return bool(transports(bluez.managed_objects(bus), device["path"]))


def connect(bus, device):
    bluez._call(bus, device["path"], bluez.DEVICE_IFACE, "ConnectProfile",
                GLib.Variant("(s)", (A2DP_SOURCE_UUID,)))


def disconnect(bus, device):
    try:
        bluez._call(bus, device["path"], bluez.DEVICE_IFACE, "DisconnectProfile",
                    GLib.Variant("(s)", (A2DP_SOURCE_UUID,)))
    except bluez.BluetoothError as error:
        text = str(error).lower()
        if "not connected" not in text and "does not exist" not in text:
            raise


class Guard:
    """Closes the speaker link the iPhone opens on its own, and keeps closing it.

    Only the saved iPhone is watched. Other devices keep their audio. One
    timer is armed at a time. It fires on the next turn, then every second
    while an A2DP transport for that phone still exists and Phone audio is off.
    """

    def __init__(self, bus, log, is_pinned=bluez.is_pinned, wanted=wanted, set_wanted=set_wanted,
                 drop=None, schedule=None, still_open=None):
        self.bus = bus
        self.log = log
        self.is_pinned = is_pinned
        self.wanted = wanted
        self.set_wanted = set_wanted
        self.drop = drop or self._drop
        self.schedule = schedule or self._schedule
        self.still_open = still_open or self._still_open
        self.devices = {}          # device path -> address
        self.transport_uuids = {}  # transport path -> uuid
        self.subscriptions = []
        self._timer = None
        self._delay_ms = FIRST_MS
        self._leash_device = ""
        self._error_logged = False   # one line per stuck stretch, not one a second

    def start(self):
        # A new session starts with the speaker off.
        self.set_wanted(False)
        sub = self.bus.signal_subscribe
        props = "org.freedesktop.DBus.Properties"
        self.subscriptions = [
            sub(bluez.BLUEZ, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded", None, None,
                Gio.DBusSignalFlags.NONE, self._on_added, None),
            sub(bluez.BLUEZ, props, "PropertiesChanged", None,
                bluez.DEVICE_IFACE, Gio.DBusSignalFlags.NONE, self._on_device, None),
            sub(bluez.BLUEZ, props, "PropertiesChanged", None,
                TRANSPORT_IFACE, Gio.DBusSignalFlags.NONE, self._on_transport, None),
        ]
        try:
            objects = bluez.managed_objects(self.bus)
        except bluez.BluetoothError as error:
            self.log(f"phone audio guard: {error}")
            return
        for path, ifaces in objects.items():
            device = ifaces.get(bluez.DEVICE_IFACE)
            if device:
                self.devices[path] = device.get("Address", "")
        for path, ifaces in objects.items():
            transport = ifaces.get(TRANSPORT_IFACE)
            if transport is not None:
                self.transport_added(path, transport)

    def stop(self):
        for sid in self.subscriptions:
            self.bus.signal_unsubscribe(sid)
        self.subscriptions = []
        self._timer = None

    def _schedule(self, delay_ms, fn):
        return GLib.timeout_add(delay_ms, lambda: (fn(), False)[1])

    def _on_added(self, _conn, _sender, _path, _iface, _member, params, _data):
        path, ifaces = params.unpack()
        if bluez.DEVICE_IFACE in ifaces:
            self.devices[path] = ifaces[bluez.DEVICE_IFACE].get("Address", "")
        if TRANSPORT_IFACE in ifaces:
            self.transport_added(path, ifaces[TRANSPORT_IFACE])

    def _on_device(self, _conn, _sender, path, _iface, _member, params, _data):
        _name, changed, _invalid = params.unpack()
        if "Connected" in changed:
            self.device_connected(path, bool(changed["Connected"]))

    def _on_transport(self, _conn, _sender, path, _iface, _member, params, _data):
        _name, changed, invalid = params.unpack()
        if "State" in changed or "State" in invalid:
            self.transport_changed(path, changed)

    def _owner(self, transport_path, props):
        device = str(props.get("Device", "")) or transport_path.split("/sep", 1)[0]
        if device == transport_path:
            device = transport_path.rsplit("/", 1)[0]
        return device, self.devices.get(device, "")

    def _remember(self, path, props):
        uuid = str(props.get("UUID", "") or self.transport_uuids.get(path, ""))
        if uuid:
            self.transport_uuids[path] = uuid
        return uuid

    def _pinned(self, path, props):
        uuid = self._remember(path, props)
        if not uuid or not is_a2dp({"UUID": uuid}):
            return ""
        device, address = self._owner(path, props)
        if not address or not self.is_pinned(address):
            return ""
        return device

    def transport_added(self, path, props):
        device = self._pinned(path, props)
        if device:
            self._arm(device)

    def transport_changed(self, path, changed):
        props = dict(changed)
        if "UUID" not in props and path in self.transport_uuids:
            props["UUID"] = self.transport_uuids[path]
        device = self._pinned(path, props)
        if device:
            self._arm(device)

    def _arm(self, device):
        """One leash. A second signal while it is waiting does not add another."""
        if self.wanted():
            return
        self._leash_device = device
        if self._timer:
            return
        delay = self._delay_ms
        self._delay_ms = RECHECK_MS
        if delay == FIRST_MS:
            self.log("iPhone opened the speaker link while Phone audio is off; closing it")
        self._timer = self.schedule(delay, self._tick)

    def _tick(self):
        self._timer = None
        if self.wanted():
            self._delay_ms = FIRST_MS
            return
        device = self._leash_device
        if not self._is_open(device):
            self._delay_ms = FIRST_MS
            return
        try:
            self.drop(device)
        except bluez.BluetoothError as error:
            # Wait out the second. Trying again in this turn is how a stuck
            # BlueZ call turns into a spin.
            self._log_error(f"could not close the speaker link: {error}")
        if self.wanted() or not self._is_open(device):
            self._delay_ms = FIRST_MS
            self._error_logged = False
            return
        self._arm(device)

    def _is_open(self, device_path):
        try:
            return bool(device_path) and bool(self.still_open(device_path))
        except bluez.BluetoothError as error:
            self._log_error(f"could not check the speaker link: {error}")
            # Assume it is still there and try once more, a second from now.
            return True

    def _log_error(self, text):
        if not self._error_logged:
            self._error_logged = True
            self.log(text)

    def _still_open(self, device_path):
        # Let a BlueZ error reach _is_open. That path treats it as "still
        # there" and tries again a second later, so one failed lookup neither
        # gives up nor retries in this same turn.
        return bool(transports(bluez.managed_objects(self.bus), device_path))

    def device_connected(self, device_path, connected):
        if connected:
            return
        address = self.devices.get(device_path, "")
        if address and self.is_pinned(address) and self.wanted():
            # Walked away or the link dropped: Phone audio does not come back by itself.
            self.set_wanted(False)
            self.log("iPhone left; Phone audio turned off")

    def _drop(self, device_path):
        try:
            disconnect(self.bus, {"path": device_path})
        except bluez.BluetoothError as error:
            self.log(f"could not close the speaker link: {error}")
