"""Background service: routes call audio, shows call notifications and, when
the user has switched it on, mirrors the phone's notifications.

Driven entirely by D-Bus signals from org.pipewire.Telephony (no polling).
"""

import os
import signal
import time
import subprocess

from gi.repository import Gio, GLib

from . import audio, bluez, contacts, phone, phoneaudio
from .control import Control
from .events import ag_path_of
from .mirror import Mirror, Toaster
from .state import CallState, CallStateMachine, InvalidTransition, from_pipewire
from .telephony import Telephony, TelephonyError

NOTIFY = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"


def log(message):
    print(message, flush=True)


DEFAULT_RINGTONE = "/usr/share/sounds/freedesktop/stereo/phone-incoming-call.oga"


class Ringer:
    """Local ringtone on the PC while a call is incoming.

    The phone's own in-band ringtone would need the Bluetooth voice link, and
    accepting that link early would pull the call to the PC even when it is
    answered on the iPhone. A local sound keeps "answer where you pick up".
    """

    def __init__(self):
        self.proc = None
        self.ringing = False

    def start(self):
        config = audio.load_config()
        if self.ringing or config.get("ringtone", True) is False:
            return
        self.ringing = True
        self._play(config.get("ringtoneFile") or DEFAULT_RINGTONE)
        log("ringing on the PC")

    def _play(self, path):
        if not self.ringing:
            return
        try:
            self.proc = Gio.Subprocess.new(["setpriv", "--pdeathsig", "TERM", "pw-play", "--media-role=Notification", path],
                                           Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error as error:
            log(f"ringtone failed: {error.message}")
            self.ringing = False
            return

        def done(proc, result):
            try:
                proc.wait_finish(result)
            except GLib.Error:
                pass
            if self.ringing and proc is self.proc:
                GLib.timeout_add(50, lambda: (self._play(path), False)[1])  # loop like the phone

        self.proc.wait_async(None, done)

    def stop(self):
        if not self.ringing:
            return
        self.ringing = False
        if self.proc:
            self.proc.force_exit()
            self.proc = None


class Daemon:
    def __init__(self):
        self.tel = Telephony()
        self.router = audio.AudioRouter()
        self.calls = {}        # path -> {"machine", "number", "name"}
        self.addresses = {}    # ag path -> bluetooth address
        self.notification_id = 0
        self.notification_call = None
        self.ringer = Ringer()
        self.mirror = Mirror(Toaster(self.tel.bus), log=log)
        self.control = Control(self.tel.bus, self.mirror)
        self.config_monitor = None
        self.speaker_guard = None

    # ---- startup --------------------------------------------------------------

    def start(self):
        # First and on its own: nothing that fails later may leave the
        # iPhone free to take the user's sound.
        self._start_speaker_guard()
        try:
            for path, ifaces in self.tel.gateways():
                address = ifaces["org.pipewire.Telephony.AudioGateway1"].get("Address", "")
                if self._ours(path, address):
                    self.addresses[path] = address
                    log(f"phone connected: {path}")
            for call in self.tel.calls():
                if ag_path_of(call["path"]) in self.addresses:
                    self._adopt(call["path"], call["state"], call["number"], call["name"])
            if self.addresses:
                if not self.calls:
                    self._calls_stay_on_phone()
                self._sync_contacts_if_stale()
        except TelephonyError as error:
            log(f"telephony not available yet: {error}")
        if not self._any_audio_call():
            restored = self.router.end_call()  # crash recovery
            if restored:
                log("restored audio settings left over from a previous session")
        self.tel.subscribe(self.on_event)
        self.tel.bus.signal_subscribe(NOTIFY, NOTIFY, "ActionInvoked", NOTIFY_PATH, None,
                                      Gio.DBusSignalFlags.NONE, self._on_action, None)
        self._sync_audio()
        self._start_mirror()

    def _start_speaker_guard(self):
        try:
            self.speaker_guard = phoneaudio.Guard(bluez.system_bus(), log)
            self.speaker_guard.start()
        except Exception as error:  # noqa: BLE001 - logged, the rest of the service still runs
            log(f"phone audio guard unavailable: {error}")

    def _start_mirror(self):
        try:
            self.control.register()
        except GLib.Error as error:
            log(f"control interface unavailable: {error.message}")
        # `omaiphone mirror on|off` only edits the config file; pick the
        # change up from there so no second way of talking to the service is needed.
        try:
            os.makedirs(os.path.dirname(audio.CONFIG_FILE), exist_ok=True)
            self.config_monitor = Gio.File.new_for_path(audio.CONFIG_FILE).monitor_file(Gio.FileMonitorFlags.NONE, None)
            self.config_monitor.connect("changed", self._config_changed)
        except (GLib.Error, OSError) as error:
            log(f"cannot watch the configuration: {error}")
        address = next((a for a in self.addresses.values() if a), None)
        if address:
            self.mirror.phone_connected(address)
        else:
            self.mirror.refresh()

    def _config_changed(self, _monitor, _file, _other, event):
        if event in (Gio.FileMonitorEvent.CHANGES_DONE_HINT, Gio.FileMonitorEvent.CREATED,
                     Gio.FileMonitorEvent.DELETED, Gio.FileMonitorEvent.RENAMED):
            self.mirror.refresh()

    # ---- events -----------------------------------------------------------------

    def _ours(self, ag_path, address):
        """Only the saved iPhone is handled; any other phone that connects is ignored."""
        if bluez.is_pinned(address):
            return True
        log(f"ignoring {ag_path}: not the saved iPhone")
        return False

    def on_event(self, event):
        kind = event["type"]
        if kind == "phone-connected" and not self._ours(event["path"], event.get("address", "")):
            return
        if kind in ("call-added", "call-state", "caller-id", "call-removed") \
                and ag_path_of(event["path"]) not in self.addresses:
            return  # a call on another phone
        if kind == "phone-connected":
            if audio.stay_disconnected():
                # Disconnect is still on. Something else brought the radio back.
                self._drop_unwanted_link(event.get("address") or "")
                return
            self.addresses[event["path"]] = event.get("address", "")
            log(f"phone connected: {event['path']}")
            if not self.calls:
                self._calls_stay_on_phone(event.get("address") or None)
            self._sync_contacts_if_stale()
            self._sync_history_later(2)
            # give the hands-free connection a moment before the data channel opens
            address = event.get("address", "")
            GLib.timeout_add_seconds(3, lambda: (self.mirror.phone_connected(address), False)[1])
        elif kind == "phone-disconnected":
            self.addresses.pop(event["path"], None)
            if not self.addresses:
                self.mirror.phone_disconnected()
            for path in [p for p in self.calls if ag_path_of(p) == event["path"]]:
                self._remove(path)
            log(f"phone disconnected: {event['path']}")
        elif kind == "call-added":
            self._adopt(event["path"], event["state"], event.get("number", ""), event.get("name", ""))
        elif kind == "call-state":
            self._set_state(event["path"], event["state"])
        elif kind == "caller-id":
            info = self.calls.get(event["path"])
            if info:
                info["number"] = event.get("number") or info["number"]
                info["name"] = event.get("name") or info["name"]
                if info["machine"].state == CallState.INCOMING:
                    self._notify_incoming(event["path"])
        elif kind == "call-removed":
            self._remove(event["path"])
        elif kind == "audio":
            log(f"audio link: {event.get('state', '')} {event.get('codec', '')}".strip())
        self._update_ringer()
        self._sync_audio()

    def _drop_unwanted_link(self, address):
        """Drop a link that came back while Disconnect is still on.

        Does not change Trusted and does not go through the CLI, so the
        journal keeps the user's click as the only disconnect action.
        """
        if not audio.stay_disconnected():
            return
        try:
            bus = bluez.system_bus()
            device = bluez.find_phone(bus, address or None)
            bluez.disconnect(bus, device)
            log("iPhone connected while Disconnect is on; disconnected it again")
        except bluez.BluetoothError as error:
            log(f"could not keep the iPhone disconnected: {error}")

    def _calls_stay_on_phone(self, address=None):
        """Default: refuse the phone's voice link so iPhone-side calls stay there."""
        address = address or next((a for a in self.addresses.values() if a), None)
        if not address:
            return
        try:
            self.tel.set_reject_sco(True, address)
        except TelephonyError as error:
            log(f"could not set RejectSCO: {error}")

    def _cli(self, *args):
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "omaiphone-ctl")
        try:
            Gio.Subprocess.new([cli, *args], Gio.SubprocessFlags.STDOUT_SILENCE)
            return True
        except GLib.Error as error:
            log(f"{' '.join(args)} could not start: {error.message}")
            return False

    def _sync_history_later(self, delay=4):
        # the phone writes the finished call into its log a moment after it ends
        GLib.timeout_add_seconds(delay, lambda: (self._cli("history", "sync"), False)[1])

    def _sync_contacts_if_stale(self, max_age=12 * 3600):
        import time
        info = contacts.cache_info()
        if info and time.time() - info["updated"] < max_age:
            return
        cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "omaiphone-ctl")
        try:
            Gio.Subprocess.new([cli, "contacts", "sync"], Gio.SubprocessFlags.STDOUT_SILENCE)
            log("syncing contacts from the phone (PBAP) in the background")
        except GLib.Error as error:
            log(f"contact sync could not start: {error.message}")

    def _adopt(self, path, state, number, name):
        machine = CallStateMachine()
        self.calls[path] = {"machine": machine, "number": number or "",
                            "name": name or contacts.lookup(number),
                            "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "adopted": state in ("active", "held")}
        log(f"call added {path}: {state} {phone.mask(number)}")
        self._set_state(path, state)

    def _set_state(self, path, value):
        info = self.calls.get(path)
        if not info:
            return
        try:
            target = from_pipewire(value)
        except ValueError:
            log(f"ignoring unknown call state {value!r}")
            return
        machine = info["machine"]
        try:
            changed = machine.transition(target)
        except InvalidTransition as error:
            log(f"unexpected transition {error}; following the phone")
            machine.state = target
            changed = True
        if not changed:
            return
        log(f"call {path}: {target.value}")
        if target == CallState.INCOMING:
            self._notify_incoming(path)
        elif self.notification_call == path:
            self._close_notification("Call answered" if target == CallState.ACTIVE else None)

    def _record(self, info):
        history = info["machine"].history
        if info.get("adopted"):
            return  # call was already running when we started: direction unknown
        if CallState.INCOMING in history:
            kind = "received" if CallState.ACTIVE in history else "missed"
        elif CallState.DIALING in history or CallState.ALERTING in history:
            kind = "dialed"
        else:
            return
        try:
            contacts.record_call(kind, info["number"], info["name"], info["started"])
            log(f"recorded {kind} call {phone.mask(info['number'])}")
        except OSError as error:
            log(f"could not record call: {error}")

    def _remove(self, path):
        if self.notification_call == path:
            self._close_notification("Missed call")
        info = self.calls.pop(path, None)
        if info:
            self._record(info)
        log(f"call removed {path}")
        self._sync_history_later()

    def _update_ringer(self):
        if any(i["machine"].state == CallState.INCOMING for i in self.calls.values()):
            self.ringer.start()
        else:
            self.ringer.stop()

    def _any_audio_call(self):
        return any(info["machine"].needs_audio for info in self.calls.values())

    def _sync_audio(self):
        if self._any_audio_call():
            path = next(p for p, i in self.calls.items() if i["machine"].needs_audio)
            address = self.addresses.get(ag_path_of(path), "")
            if self.router.load_state() is None:
                self.router.start_call(address)
                # WirePlumber links the SCO streams itself; report once they exist.
                GLib.timeout_add(1500, self._report_audio, address)
        else:
            if self.router.end_call():
                log("audio settings checked/restored")
            if self.addresses and not self.calls:
                self._calls_stay_on_phone()

    def _check_call_volume(self, address):
        """The iPhone remembers a call volume per device; at 0 every call on the PC is silent."""
        try:
            _path, ifaces = self.tel.gateway(address or None)
            level = ifaces["org.pipewire.Telephony.AudioGateway1"].get("SpeakerVolume") if ifaces else None
            if level == 0:
                self.tel.set_speaker_volume(15, address or None)
                log("call volume on the iPhone was 0 for this PC; set it to full")
        except (TelephonyError, KeyError) as error:
            log(f"could not check the call volume: {error}")

    def _report_audio(self, address):
        self._check_call_volume(address)
        try:
            info = self.router.describe(address)
            if info["muted"]:
                # WirePlumber restores the last mute state of the stream, so a
                # call muted at its end would start muted. Always start unmuted.
                self.router.set_mute(False, address)
                log("microphone was restored muted by WirePlumber; unmuted for the new call")
        except RuntimeError as error:
            log(f"audio check failed: {error}")
            return False
        if info["routed"] and audio.noise_suppression_enabled() and not info["noiseSuppression"]:
            try:
                self.router.enhance(address)
                log("noise suppression and echo cancellation (WebRTC) active")
            except RuntimeError as error:
                log(f"noise suppression not available, using the raw microphone: {error}")
        if info["routed"]:
            log(f"audio: phone -> {info['output']}, {info['microphone']} -> phone ({info['rate']})")
        else:
            if self._any_audio_call():
                return True  # GLib repeats this check until the streams exist
            log("audio: call ended before its audio streams appeared")
        return False

    # ---- notifications ----------------------------------------------------------------

    def _notify_incoming(self, path):
        if audio.load_config().get("notifications", True) is False:
            return  # disabled by the user: omaiphone notifications off
        info = self.calls[path]
        title = "Incoming call"
        # The pop-up shows markup and links, and the name comes from the phone.
        name, number = GLib.markup_escape_text(info["name"] or ""), GLib.markup_escape_text(info["number"] or "")
        body = name or number or "Unknown caller"
        if name and number:
            body = f"{name}\n{number}"
        # Omarchy's notification popups have no buttons; a click invokes the
        # "default" action. Answer/Decline buttons live in the bar panel.
        body += "\nClick to answer · Decline in the iPhone panel"
        actions = ["default", "Answer", "answer", "Answer", "decline", "Decline"]
        # Omarchy keeps a critical pop-up until it is clicked and ignores
        # CloseNotification, so the call pop-up is a normal one with a timeout
        # and gets replaced (same id) once the call is answered or missed.
        hints = {"urgency": GLib.Variant("y", 1), "category": GLib.Variant("s", "call.incoming")}
        try:
            result = self.tel.bus.call_sync(
                NOTIFY, NOTIFY_PATH, NOTIFY, "Notify",
                GLib.Variant("(susssasa{sv}i)", ("iPhone", self.notification_id, "phone", title, body,
                                                 actions, hints, 30000)),
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None)
            self.notification_id = result.unpack()[0]
            self.notification_call = path
        except GLib.Error as error:
            log(f"notification failed: {error.message}")

    def _close_notification(self, outcome=None):
        """Take the incoming-call pop-up down.

        Omarchy ignores CloseNotification for pop-ups that are on screen, so the
        pop-up is replaced (same id) with a short one saying what happened.
        """
        if self.notification_id:
            info = self.calls.get(self.notification_call) or {}
            who = GLib.markup_escape_text(info.get("name") or info.get("number") or "Unknown caller")
            title, urgency, timeout = (outcome, 1, 6000) if outcome else ("Call ended", 0, 3000)
            if outcome == "Call answered":
                urgency, timeout = 0, 3000
            try:
                self.tel.bus.call_sync(
                    NOTIFY, NOTIFY_PATH, NOTIFY, "Notify",
                    GLib.Variant("(susssasa{sv}i)", ("iPhone", self.notification_id, "phone", title, who, [],
                                                     {"urgency": GLib.Variant("y", urgency),
                                                      "transient": GLib.Variant("b", outcome != "Missed call")},
                                                     timeout)),
                    GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None)
            except GLib.Error:
                pass
            try:
                self.tel.bus.call_sync(NOTIFY, NOTIFY_PATH, NOTIFY, "CloseNotification",
                                       GLib.Variant("(u)", (self.notification_id,)), None,
                                       Gio.DBusCallFlags.NONE, 5000, None)
            except GLib.Error:
                pass
        self.notification_id = 0
        self.notification_call = None

    def _on_action(self, _conn, _sender, _path, _iface, _member, params, _data):
        notification_id, action = params.unpack()
        if notification_id != self.notification_id or not self.notification_call:
            return
        path = self.notification_call
        try:
            if action in ("default", "answer"):
                # Same as the panel's Answer: this call's audio belongs to the PC.
                self.tel.set_reject_sco(False, self.addresses.get(ag_path_of(path)) or None)
                self.tel.answer(path)
                log("answered from notification")
            elif action == "decline":
                self.tel.hangup(path)
                log("declined from notification")
        except TelephonyError as error:
            log(f"notification action failed: {error}")


def run():
    daemon = Daemon()
    daemon.start()
    loop = GLib.MainLoop()

    def stop():
        daemon.ringer.stop()
        daemon.router.end_call()
        daemon.mirror.stop()
        daemon.control.unregister()
        if daemon.speaker_guard:
            daemon.speaker_guard.stop()
        phoneaudio.set_wanted(False)
        loop.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, stop)
    log("omaiphone daemon running")
    loop.run()
