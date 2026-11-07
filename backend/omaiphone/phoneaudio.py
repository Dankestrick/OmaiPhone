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
A2DP_UUIDS = (A2DP_SOURCE_UUID, A2DP_SINK_UUID)
TRANSPORT_IFACE = "org.bluez.MediaTransport1"
FLAG_FILE = os.path.join(RUNTIME_DIR, "phone-audio")
SETTLE_MS = 1500
CLOSE_TRIES = 4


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
    """Closes the speaker link the iPhone (or WirePlumber) opens on its own.

    Only the saved iPhone is watched. Other devices keep their audio.
    """

    def __init__(self, bus, log, is_pinned=bluez.is_pinned, wanted=wanted, set_wanted=set_wanted,
                 drop=None, schedule=None, still_open=None):
        self.bus = bus
        self.log = log
        self.is_pinned = is_pinned
        self.wanted = wanted
        self.set_wanted = set_wanted
        self.drop = drop or self._drop
        # A close sent while the iPhone is still setting the link up is
        # accepted and then ignored, so wait for it to settle and check.
        self.schedule = schedule or (lambda fn: GLib.timeout_add(SETTLE_MS, lambda: (fn(), False)[1]))
        self.still_open = still_open or self._still_open
        self.devices = {}       # device path -> address
        self.subscriptions = []

    def start(self):
        # A new session starts with the speaker off.
        self.set_wanted(False)
        sub = self.bus.signal_subscribe
        self.subscriptions = [
            sub(bluez.BLUEZ, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded", None, None,
                Gio.DBusSignalFlags.NONE, self._on_added, None),
            sub(bluez.BLUEZ, "org.freedesktop.DBus.Properties", "PropertiesChanged", None,
                bluez.DEVICE_IFACE, Gio.DBusSignalFlags.NONE, self._on_props, None),
        ]
        try:
            objects = bluez.managed_objects(self.bus)
        except bluez.BluetoothError as error:
            self.log(f"phone audio guard: {error}")
            return
        for path, ifaces in objects.items():
            props = ifaces.get(bluez.DEVICE_IFACE)
            if props:
                self.devices[path] = props.get("Address", "")
        for path, ifaces in objects.items():
            props = ifaces.get(TRANSPORT_IFACE)
            if props is not None:
                self.transport_added(path, props)

    def stop(self):
        for sid in self.subscriptions:
            self.bus.signal_unsubscribe(sid)
        self.subscriptions = []

    def _on_added(self, _conn, _sender, _path, _iface, _member, params, _data):
        path, ifaces = params.unpack()
        if bluez.DEVICE_IFACE in ifaces:
            self.devices[path] = ifaces[bluez.DEVICE_IFACE].get("Address", "")
        if TRANSPORT_IFACE in ifaces:
            self.transport_added(path, ifaces[TRANSPORT_IFACE])

    def _on_props(self, _conn, _sender, path, _iface, _member, params, _data):
        _name, changed, _invalid = params.unpack()
        if "Connected" in changed:
            self.device_connected(path, bool(changed["Connected"]))

    def _owner(self, transport_path, props):
        device = str(props.get("Device", "")) or transport_path.rsplit("/", 1)[0]
        return device, self.devices.get(device, "")

    def transport_added(self, path, props):
        if not is_a2dp(props):
            return
        device, address = self._owner(path, props)
        if not address or not self.is_pinned(address):
            return
        if self.wanted():
            return
        self.log("iPhone opened the speaker link while Phone audio is off; closing it")
        self.schedule(lambda: self._close(device, CLOSE_TRIES))

    def _close(self, device, tries):
        if self.wanted():
            return
        self.drop(device)
        if tries > 1:
            self.schedule(lambda: self._recheck(device, tries - 1))

    def _recheck(self, device, tries):
        if self.still_open(device):
            self.log("speaker link is still open; closing it again")
            self._close(device, tries)

    def _still_open(self, device_path):
        try:
            return bool(transports(bluez.managed_objects(self.bus), device_path))
        except bluez.BluetoothError:
            return False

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
