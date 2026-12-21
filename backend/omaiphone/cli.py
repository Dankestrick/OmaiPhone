"""omaiphone command line interface."""

import argparse
import json
import os
import signal
import subprocess
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import ancs, audio, bluez, contacts, control, notifications, phone, phoneaudio  # noqa: E402
from .linkpolicy import Gate  # noqa: E402
from .telephony import Telephony, TelephonyError  # noqa: E402

# Panel switches (Settings tab): config key -> default.
SETTINGS = {
    "openOnIncomingCall": True,   # open the panel when a call comes in
    "ringtone": True,             # ring on the PC
    "notifications": True,        # desktop pop-up for incoming calls
    "noiseSuppression": True,     # WebRTC noise suppression during calls
    "mirror": False,              # show the iPhone's notifications on this PC
    "mirrorToasts": True,         # pop-ups for those notifications
}

LAST_NUMBER_FILE = os.path.join(audio.STATE_DIR, "last-number")

# The shell keeps everything a --json command prints, so output is capped here.
MAX_JSON_BYTES = 1024 * 1024
CONTACTS_MAX = 5000
CONTACT_NUMBERS_MAX = 8
HISTORY_MAX = 500
TEXT_MAX = 200
ERROR_MAX = 400
ANSWERABLE = ("incoming", "waiting")
ENDABLE = ("dialing", "alerting", "active", "held", "incoming", "waiting")


class UserError(Exception):
    pass


# A "-" argument means the value is one line on stdin, so a phone number or
# keypad digit is not a process argument. Anything longer is refused.
STDIN_ARG_MAX = 256


def private_arg(value, what, limit=STDIN_ARG_MAX):
    """Return a CLI value. ``-`` reads one line from stdin and does not echo it."""
    if value != "-":
        return value
    line = sys.stdin.readline(limit + 1)
    if line == "":
        raise UserError(f"no {what} given")
    ended = line.endswith("\n")
    if ended:
        line = line[:-1]
        if line.endswith("\r"):
            line = line[:-1]
    if len(line) > limit:
        raise UserError(f"{what} is too long")
    return line


def log(message):
    print(message, file=sys.stderr, flush=True)


def emit_json(value, fallback):
    """Print value as one JSON line, or fallback when it would pass MAX_JSON_BYTES."""
    text = json.dumps(value)
    if len(text.encode()) > MAX_JSON_BYTES:
        text = json.dumps(fallback)
    print(text, flush=True)


def _clip(value, limit=TEXT_MAX):
    return str(value or "")[:limit]


# ---- status ---------------------------------------------------------------------

def collect_status(mask_numbers=False):
    status = {"bluetooth": None, "phone": None, "hfp": False, "calls": [], "call": None,
              "transport": None, "audio": None, "volume": None, "errors": [], "mirror": None}
    try:
        sysbus = bluez.system_bus()
        path, props = bluez.adapter(sysbus)
        status["bluetooth"] = {"adapter": path.rsplit("/", 1)[-1], "powered": bool(props.get("Powered")),
                               "address": props.get("Address", "")}
        if any(d["paired"] for d in bluez.devices(sysbus, phones_only=True)):
            status["phone"] = bluez.find_phone(sysbus)
    except bluez.BluetoothError as error:
        status["errors"].append(str(error))

    try:
        tel = Telephony()
        address = status["phone"]["address"] if status["phone"] else None
        ag_path, ifaces = tel.gateway(address) if address else (None, None)  # never another phone's calls
        if ag_path:
            status["hfp"] = True
            ag = ifaces["org.pipewire.Telephony.AudioGateway1"]
            status["volume"] = {"speaker": ag.get("SpeakerVolume"), "microphone": ag.get("MicrophoneVolume")}
            status["calls"] = tel.calls(ag_path)
            status["transport"] = tel.transport(ag_path)
    except TelephonyError as error:
        status["errors"].append(str(error))

    index = contacts.load_index()
    for c in status["calls"]:
        if not c["name"]:
            c["name"] = contacts.lookup(c["number"], index)
    live = [c for c in status["calls"] if c["state"] != "disconnected"]
    order = {"incoming": 0, "waiting": 1, "active": 2, "alerting": 3, "dialing": 4, "held": 5}
    live.sort(key=lambda c: order.get(c["state"], 9))
    status["call"] = live[0] if live else None

    try:
        address = status["phone"]["address"] if status["phone"] else None
        status["audio"] = audio.AudioRouter().describe(address)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        status["errors"].append(f"audio: {error}")

    # Notifications and media are held by the background service; this is its last report.
    mirror = notifications.read_state()
    mirror["enabled"] = notifications.mirror_enabled(audio.load_config())
    if not mirror["enabled"] or not (status["phone"] and status["phone"]["connected"]):
        mirror.update(notifications=[], media=dict(notifications.EMPTY_MEDIA), detail="")
        mirror["state"] = "waiting" if mirror["enabled"] else "off"
    elif mirror["state"] == "off":
        mirror["state"] = "waiting"   # switched on, the service has not reported yet
    mirror["count"] = len(mirror["notifications"])
    # The Battery Service read by the background service is exact; the hands-free
    # link only reports 20 % steps.
    if mirror.get("battery") is not None and status["phone"] and status["phone"]["connected"]:
        status["phone"]["battery"] = mirror["battery"]
    if mask_numbers:
        mirror["notifications"] = []   # diagnostics never carry notification texts
    status["mirror"] = mirror

    call = status["call"]
    status["missedUnseen"] = contacts.unseen_missed(contacts.merged_history())
    config = audio.load_config()
    status["settings"] = {key: bool(config.get(key, default)) if isinstance(config.get(key, default), bool) else default
                          for key, default in SETTINGS.items()}
    # Diagnostics do not say which apps are on the phone.
    status["mutedApps"] = [] if mask_numbers else notifications.muted_apps(config)
    # The background service is a child of the Omarchy shell; it owns this bus name while it runs.
    status["service"] = "active" if control.running() else "inactive"
    status["capabilities"] = {
        "canDial": status["hfp"],
        "canAnswer": bool(call and call["state"] in ANSWERABLE),
        "canReject": bool(call and call["state"] in ANSWERABLE),
        "canHangup": bool(call and call["state"] in ENDABLE),
        "canSendTones": bool(call and call["state"] == "active"),
        "canMute": bool(status["audio"] and status["audio"].get("routed")),
        "canTakeOver": bool(call and call["state"] in ("active", "held", "dialing", "alerting")
                            and not (status["audio"] and status["audio"].get("routed"))),
        "hasCallerId": bool(call and call["number"]),
        "hasWidebandAudio": bool(status["transport"] and status["transport"].get("wideband")),
        "hasPhonebook": bool(index),
        "hasOperator": False,
        "hasSignal": False,
        "hasBattery": bool(status["phone"] and status["phone"].get("battery") is not None),
        "canMirror": bool(status["phone"] and status["phone"]["connected"]),
        "canControlMedia": mirror["state"] == "ready" and bool(mirror["media"].get("available")),
    }
    on = False
    if status["phone"] and status["phone"]["connected"]:
        try:
            on = phoneaudio.playing(bluez.system_bus(), status["phone"])
        except bluez.BluetoothError:
            on = False
    status["phoneAudio"] = {"wanted": phoneaudio.wanted(), "on": on}
    status["capabilities"]["canPhoneAudio"] = bool(status["phone"] and status["phone"]["connected"]
                                                   and not audio.stay_disconnected())
    if mask_numbers:
        for c in status["calls"]:
            c["number"] = phone.mask(c["number"])
    return status


def print_status(status):
    p = status["phone"]
    bt = status["bluetooth"]
    print(f"Bluetooth:  {'on' if bt and bt['powered'] else 'off/unavailable'}")
    if not p:
        print("iPhone:     not paired (run: omaiphone-ctl pair)")
    else:
        print(f"iPhone:     {p['name']} - {'connected' if p['connected'] else 'paired, not connected'}")
    if p and p.get("battery") is not None:
        print(f"Battery:    {p['battery']}%")
    print(f"Profile:    {'HFP (hands-free)' if status['hfp'] else 'HFP not connected'}")
    call = status["call"]
    print(f"Call state: {call['state'] if call else 'idle'}")
    if call:
        print(f"Caller:     {call['number'] or call['name'] or 'unknown (no caller ID)'}")
    t = status["transport"]
    if t:
        print(f"Audio link: {t['state'] or '-'}{' / ' + t['codec'] if t['codec'] else ''}")
    a = status["audio"]
    if a:
        print(f"Audio:      {'call audio active' if a['routed'] else 'no call audio'}{' (microphone muted)' if a.get('muted') else ''}")
        print(f"Microphone: {a['microphone']}")
        print(f"Noise supp: {'active' if a.get('noiseSuppression') else ('on (starts with the call)' if a.get('noiseSuppressionEnabled') else 'off')}")
        print(f"Output:     {a['output']}")
    print(f"Mirror:     {mirror_summary(status['mirror'])}")
    for error in status["errors"]:
        print(f"Error:      {error}")


MIRROR_STATES = {
    "off": "off (turn on with: omaiphone-ctl mirror on)",
    "waiting": "waiting for the iPhone",
    "connecting": "connecting",
    "discovering": "connecting",
    "needs-permission": "the iPhone has not allowed it yet",
    "unsupported": "this phone offers no notification service",
}


def mirror_summary(mirror):
    """One line about the notification mirror; never any notification text."""
    if not mirror:
        return "unknown"
    if mirror["state"] == "ready":
        count = mirror.get("count", len(mirror["notifications"]))
        return f"on, {count} notification{'' if count == 1 else 's'} on the iPhone"
    text = MIRROR_STATES.get(mirror["state"], mirror["state"])
    if mirror["state"] == "waiting" and mirror.get("detail"):
        text += f" ({mirror['detail']})"
    return text


# ---- helpers ----------------------------------------------------------------------

class PhoneTelephony(Telephony):
    """Telephony bound to the saved iPhone, so an action never reaches another phone."""

    def __init__(self):
        super().__init__()
        self.phone = bluez.find_phone(bluez.system_bus())["address"]

    def require_gateway(self, address=None):
        return super().require_gateway(address or self.phone)


def telephony_and_calls():
    tel = PhoneTelephony()
    ag_path, _ = tel.require_gateway()
    return tel, ag_path, tel.calls(ag_path)


def find_call(calls, states):
    for call in calls:
        if call["state"] in states:
            return call
    return None


# ---- commands ---------------------------------------------------------------------

def cmd_status(args):
    status = collect_status(mask_numbers=args.mask)
    if args.json:
        emit_json(status, {"errors": ["status too large"]})
    else:
        print_status(status)


def cmd_devices(args):
    devs = bluez.devices(bluez.system_bus(), phones_only=not args.all)
    if args.json:
        print(json.dumps(devs))
        return
    if not devs:
        print("No phones known to BlueZ. Pair one with: omaiphone-ctl pair")
    for d in devs:
        flags = [f for f, on in (("paired", d["paired"]), ("trusted", d["trusted"]),
                                  ("connected", d["connected"]), ("HFP", d["hfp"])) if on]
        print(f"{d['address']}  {d['name']}  [{', '.join(flags) or 'not paired'}]")


def cmd_connect(args):
    bus = bluez.system_bus()
    device = bluez.find_phone(bus, args.address)
    # Clear before the radio comes up, or the calls daemon treats this
    # connection as a surprise and drops it again.
    audio.set_stay_disconnected(False)
    # Wake a texts retry that is sitting out a flap, and start that ladder
    # over. Hands-free connects here, without waiting for the ladder.
    Gate().reset()
    try:
        bluez.set_property(bus, device["path"], bluez.DEVICE_IFACE, "Trusted", GLib.Variant("b", True))
    except bluez.BluetoothError:
        pass
    print(f"Connecting to {device['name']} (HFP)...")
    bluez.connect(bus, device)
    if args.address:
        bluez.pin(device)  # the phone picked by hand becomes the iPhone
    tel = Telephony()
    loop = GLib.MainLoop()
    found = {"ok": tel.gateway(device["address"])[0] is not None}
    if not found["ok"]:
        def on_event(event):
            if event["type"] == "phone-connected":
                found["ok"] = True
                loop.quit()
        tel.subscribe(on_event)
        GLib.timeout_add_seconds(15, loop.quit)
        loop.run()
    if not found["ok"]:
        raise UserError("Bluetooth connected, but no HFP audio gateway appeared in PipeWire within 15 s")
    print("Connected. Calls can be made and received now.")


def cmd_phone_audio(args):
    """Let the iPhone play its sound through this PC, or stop it."""
    bus = bluez.system_bus()
    device = bluez.find_phone(bus)
    if args.state == "off":
        phoneaudio.set_wanted(False)
        phoneaudio.disconnect(bus, device)
        print("Phone audio is off. The iPhone keeps its sound.")
        return
    if audio.stay_disconnected() or not device["connected"]:
        raise UserError("Connect the iPhone first")
    phoneaudio.set_wanted(True)
    try:
        phoneaudio.connect(bus, device)
    except bluez.BluetoothError:
        phoneaudio.set_wanted(False)
        raise
    print("Phone audio is on. It turns off when the iPhone leaves or disconnects.")


def cmd_forget(_args):
    """Remove the saved iPhone from this PC. Its address stays saved."""
    bluez.forget(bluez.system_bus())
    print("Removed the saved iPhone from this PC. Pair it again to reconnect.")


def cmd_disconnect(args):
    bus = bluez.system_bus()
    device = bluez.find_phone(bus, args.address)
    # Set before Disconnect returns. The texts daemon sees the drop and
    # would otherwise bring hands-free back up after the flap wait.
    audio.set_stay_disconnected(True)
    phoneaudio.set_wanted(False)
    # Trusted is what lets the iPhone open HFP, A2DP and MAP on its own.
    # Clearing it stops that. Blocked would mark the phone blocked in every
    # Bluetooth list and would stick if this program exited, so the phone
    # stays paired and only loses trust until Connect.
    try:
        bluez.set_property(bus, device["path"], bluez.DEVICE_IFACE, "Trusted", GLib.Variant("b", False))
    except bluez.BluetoothError:
        pass
    bluez.disconnect(bus, device)
    print(f"Disconnected {device['name']}.")


def cmd_call(args):
    number = phone.normalize(private_arg(args.number, "number"))
    tel = PhoneTelephony()
    tel.set_reject_sco(False)  # this call belongs to the PC: accept its audio
    tel.dial(number)
    audio.write_private(LAST_NUMBER_FILE, number)
    print(f"Dialing {number} ...")


def cmd_redial(_args):
    try:
        with open(LAST_NUMBER_FILE) as handle:
            number = handle.read().strip()
    except FileNotFoundError:
        raise UserError("no number has been dialed from this PC yet")
    number = phone.normalize(number)
    tel = PhoneTelephony()
    tel.set_reject_sco(False)
    tel.dial(number)
    print(f"Dialing {number} ...")


def cmd_take(_args):
    """Move the audio of a call running on the iPhone to the PC."""
    tel, _, calls = telephony_and_calls()
    if not find_call(calls, ("active", "dialing", "alerting", "held")):
        raise UserError("there is no call to take over")
    tel.set_reject_sco(False)
    tel.activate_audio()
    print("Call audio moved to the PC.")


def cmd_answer(_args):
    tel, _, calls = telephony_and_calls()
    call = find_call(calls, ANSWERABLE)
    if not call:
        raise UserError("there is no incoming call")
    tel.set_reject_sco(False)
    tel.answer(call["path"])
    print("Call answered.")


def cmd_reject(_args):
    tel, _, calls = telephony_and_calls()
    call = find_call(calls, ANSWERABLE)
    if not call:
        raise UserError("there is no incoming call")
    tel.hangup(call["path"])
    print("Call rejected.")


def cmd_hangup(_args):
    tel, _, calls = telephony_and_calls()
    live = [c for c in calls if c["state"] in ENDABLE]
    if not live:
        raise UserError("there is no call to hang up")
    for call in live:
        tel.hangup(call["path"])
    print("Call ended.")


def cmd_tones(args):
    tones = private_arg(args.tones, "tones")
    if not phone.valid_dtmf(tones):
        raise UserError("tones may only contain 0-9, *, #, A-D")
    tel, _, calls = telephony_and_calls()
    if not find_call(calls, ("active",)):
        raise UserError("tones can only be sent during an active call")
    tel.send_tones(tones)


def cmd_mute(args):
    router = audio.AudioRouter()
    target = {"on": True, "off": False}.get(args.state, not router.is_muted())
    router.set_mute(target)
    if router.is_muted() != target:
        raise UserError("the phone audio stream did not change its mute state")
    journal(f"microphone {'muted' if target else 'unmuted'} for the call")
    print("Microphone muted." if target else "Microphone unmuted.")


def cmd_noise(args):
    config = audio.load_config()
    if args.state in ("on", "off"):
        config["noiseSuppression"] = args.state == "on"
        audio.save_config(config)
        router = audio.AudioRouter()
        state = router.load_state()
        if state and args.state == "off":
            router.remove_filter()
            # streams fall back to the default devices once the filter is gone
        elif state and args.state == "on":
            router.enhance(state.get("address"))
    enabled = audio.noise_suppression_enabled()
    print(f"Noise suppression: {'on' if enabled else 'off'}")


def cmd_ringtone(args):
    config = audio.load_config()
    if args.state in ("on", "off"):
        config["ringtone"] = args.state == "on"
        audio.save_config(config)
    if args.file:
        if not os.path.isfile(args.file):
            raise UserError(f"file not found: {args.file}")
        config["ringtoneFile"] = os.path.abspath(args.file)
        audio.save_config(config)
    enabled = config.get("ringtone", True) is not False
    print(f"PC ringtone: {'on' if enabled else 'off'} ({config.get('ringtoneFile', 'default')})")


def cmd_notifications(args):
    config = audio.load_config()
    if args.state in ("on", "off"):
        config["notifications"] = args.state == "on"
        audio.save_config(config)
    enabled = config.get("notifications", True) is not False
    print(f"Incoming call notifications: {'on' if enabled else 'off'}")


MIRROR_NOTE = """Notifications of your iPhone will be shown on this PC.

Their texts are kept in memory and in a private file that is deleted at logout
(%s). They are not written to logs.
If nothing arrives, look on the iPhone under Settings > Bluetooth > (i) next to
this computer for a switch that shares system notifications, and turn it on."""


def cmd_mirror(args):
    config = audio.load_config()
    action = args.action
    if action in ("on", "off"):
        config["mirror"] = action == "on"
        audio.save_config(config)
        if action == "on":
            print(MIRROR_NOTE % notifications.STATE_FILE)
        else:
            print("iPhone notifications are no longer shown on this PC.")
        return
    if action in ("mute", "unmute"):
        if not args.target:
            raise UserError(f"which app? usage: omaiphone-ctl mirror {action} <app id> (see: mirror list)")
        name = next((n.get("app") for n in notifications.read_state()["notifications"]
                     if n.get("appId") == args.target), "")
        notifications.set_app_muted(config, args.target, action == "mute", name)
        audio.save_config(config)
        print(f"{args.target}: {'listed without a pop-up' if action == 'mute' else 'pops up again'}")
        return
    if action == "popups":
        if args.target not in ("on", "off"):
            raise UserError("usage: omaiphone-ctl mirror popups on|off")
        config["mirrorToasts"] = args.target == "on"
        audio.save_config(config)
        print(f"Pop-ups for iPhone notifications: {args.target}")
        return
    if action == "dismiss":
        if args.target == "all":
            print(f"asked the iPhone to clear {control.call('DismissAll', reply='(u)')} notifications")
            return
        if not (args.target or "").isdigit():
            raise UserError("usage: omaiphone-ctl mirror dismiss <uid>|all (uids: mirror list)")
        if not control.call("Dismiss", GLib.Variant("(u)", (int(args.target),))):
            raise UserError("that notification is not on the iPhone any more, or the phone is not connected")
        print("cleared on the iPhone")
        return

    status = notifications.read_state()
    status["enabled"] = notifications.mirror_enabled(config)
    if not status["enabled"]:
        status.update(state="off", notifications=[])
    elif status["state"] == "off":
        status.update(state="waiting", detail="the background service has not reported yet")
    if action == "list":
        if args.json:
            print(json.dumps(status["notifications"], ensure_ascii=False, indent=2))
            return
        for n in status["notifications"]:
            text = " - ".join(part for part in (n["title"], n["subtitle"], n["message"]) if part)
            print(f"{n['uid']:>6}  {n['date'][11:16] or '     '}  {n['app']}: {text}")
        if not status["notifications"]:
            print("no notifications" if status["state"] == "ready" else mirror_summary(status))
        return
    status["count"] = len(status["notifications"])
    print(f"iPhone notifications: {mirror_summary(status)}")
    print(f"Pop-ups: {'on' if config.get('mirrorToasts', True) is not False else 'off'}")
    muted = notifications.muted_apps(config)
    if muted:
        print("Without pop-up: " + ", ".join(app["id"] for app in muted))


def cmd_setting(args):
    config = audio.load_config()
    config[args.key] = args.state == "on"
    audio.save_config(config)
    print(f"{args.key}: {args.state}")


def cmd_media(args):
    if not control.call("Media", GLib.Variant("(s)", (args.action,))):
        raise UserError("the iPhone is not connected for media control (needs: omaiphone-ctl mirror on)")


def cmd_contacts(args):
    if args.action == "sync":
        device = bluez.find_phone(bluez.system_bus())
        print(f"Downloading contacts from {device['name']} (PBAP)...")
        count = contacts.sync(device["address"])
        print(f"{count} contacts with phone numbers saved.")
    elif args.action == "list":
        entries = contacts.load_contacts()
        if args.json:
            trimmed = [{"name": _clip(c.get("name")),
                        "numbers": [_clip(n, 40) for n in c.get("numbers", [])[:CONTACT_NUMBERS_MAX]]}
                       for c in entries[:CONTACTS_MAX]]
            emit_json(trimmed, [])
        else:
            for c in entries:
                print(f"{c['name']}: {', '.join(c['numbers'])}")
    elif args.action == "lookup":
        name = contacts.lookup(args.number)
        print(name or "not in contacts")
    elif args.action == "clear":
        try:
            os.remove(contacts.CACHE_FILE)
        except FileNotFoundError:
            pass
        print("Contact cache deleted.")
    else:
        info = contacts.cache_info()
        if not info:
            print("No contacts synced yet (omaiphone-ctl contacts sync).")
        else:
            import time
            print(f"{info['count']} contacts, synced {time.strftime('%Y-%m-%d %H:%M', time.localtime(info['updated']))}")


def cmd_history(args):
    if args.action == "sync":
        device = bluez.find_phone(bluez.system_bus())
        entries = contacts.sync_history(device["address"])
        print(f"{len(entries)} calls synced from the iPhone.")
        return
    if args.action == "seen":
        contacts.mark_seen()
        return
    data = contacts.merged_history()
    if args.json:
        emit_json({"entries": data["entries"][:HISTORY_MAX], "unseenMissed": contacts.unseen_missed(data)},
                  {"entries": [], "unseenMissed": 0})
        return
    labels = {"missed": "missed  ", "received": "incoming", "dialed": "outgoing"}
    for e in data["entries"]:
        print(f"{e['time'].replace('T', ' ')}  {labels.get(e['type'], e['type'])}  {e['name'] or e['number']}")


def cmd_volume(args):
    if not 0 <= args.percent <= 100:
        raise UserError("volume must be between 0 and 100")
    PhoneTelephony().set_speaker_volume(round(args.percent * 15 / 100))
    print(f"Call volume set to {args.percent}%.")


def cmd_pair(args):
    bus = bluez.system_bus()
    adapter_path, props = bluez.adapter(bus)
    if not props.get("Powered"):
        bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "Powered", GLib.Variant("b", True))

    def confirm(name, passkey):
        if passkey is None:
            question = f"Allow {name} to pair? [y/N] "
        else:
            question = f"\n{name} wants to pair.\nDoes the iPhone show the code {passkey}? [y/N] "
        try:
            return input(question).strip().lower() in ("y", "yes", "j", "ja")
        except EOFError:
            return False

    agent = bluez.PairingAgent(bus, confirm)
    agent.register()
    before = {d["address"] for d in bluez.devices(bus) if d["paired"]}
    was_pairable = bool(props.get("Pairable"))
    bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "Pairable", GLib.Variant("b", True))
    bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "DiscoverableTimeout", GLib.Variant("u", args.timeout))
    bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "Discoverable", GLib.Variant("b", True))
    name = props.get("Alias") or props.get("Name")
    print(f"This PC is visible as \"{name}\" for {args.timeout} s.")
    print("On the iPhone: Settings > Bluetooth > tap the PC's name. Confirm the code on both sides.")

    loop = GLib.MainLoop()
    result = {"device": None}

    def check():
        for d in bluez.devices(bus):
            if d["paired"] and d["address"] not in before:
                result["device"] = d
                loop.quit()
                return False
        return True

    GLib.timeout_add(1000, check)
    GLib.timeout_add_seconds(args.timeout, loop.quit)
    try:
        loop.run()
    finally:
        try:
            bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "Discoverable", GLib.Variant("b", False))
            if not was_pairable:
                # Left pairable, other devices could keep asking to pair later.
                bluez.set_property(bus, adapter_path, bluez.ADAPTER_IFACE, "Pairable", GLib.Variant("b", False))
        except bluez.BluetoothError:
            pass
        agent.unregister()

    device = result["device"]
    if not device:
        raise UserError("no new device was paired")
    if not device["phone"]:
        raise UserError(f"{device['name']} paired, but it is not a phone; it was not saved as the iPhone "
                        "(remove it in the Bluetooth settings if it should not be there)")
    audio.set_stay_disconnected(False)
    bluez.set_property(bus, device["path"], bluez.DEVICE_IFACE, "Trusted", GLib.Variant("b", True))
    bluez.pin(device)
    print(f"Paired and trusted: {device['name']} ({device['address']})")
    print("Next: omaiphone-ctl connect")


def _die_with_parent():
    """Let the kernel end this process when its parent (the shell) exits."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
        if os.getppid() == 1:
            sys.exit(0)  # parent already gone
    except OSError:
        pass


def cmd_watch(args):
    """Print a JSON status line now and after every telephony/Bluetooth change (no polling)."""
    _die_with_parent()
    tel = Telephony()
    loop = GLib.MainLoop()
    pending = {"id": 0}

    def emit():
        pending["id"] = 0
        emit_json(collect_status(mask_numbers=args.mask), {"errors": ["status too large"]})
        return False

    def schedule(*_):
        if not pending["id"]:
            pending["id"] = GLib.timeout_add(150, emit)

    tel.subscribe(lambda _event: schedule())
    sysbus = bluez.system_bus()
    for interface in (bluez.DEVICE_IFACE, bluez.BATTERY_IFACE):
        sysbus.signal_subscribe(bluez.BLUEZ, "org.freedesktop.DBus.Properties", "PropertiesChanged", None,
                                interface, Gio.DBusSignalFlags.NONE, schedule, None)

    # The background service reports notifications and media through a file
    # in the runtime directory; so does `mirror on|off` through the config.
    monitors = []
    for path in (notifications.STATE_FILE, audio.CONFIG_FILE):
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            monitor = Gio.File.new_for_path(path).monitor_file(Gio.FileMonitorFlags.NONE, None)
            monitor.connect("changed", schedule)
            monitors.append(monitor)
        except (GLib.Error, OSError) as error:
            log(f"cannot watch {path}: {error}")

    # Mute changes of the call streams produce no D-Bus signal; PipeWire's
    # event stream (pactl subscribe) reports them, so every panel stays in sync.
    proc = None
    try:
        # --pdeathsig: pactl ends together with this process, even on SIGKILL
        proc = Gio.Subprocess.new(["setpriv", "--pdeathsig", "TERM", "pactl", "subscribe"], Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        reader = Gio.DataInputStream.new(proc.get_stdout_pipe())

        def on_line(stream, result):
            line, _length = stream.read_line_finish_utf8(result)
            if line is None:
                return
            if "source-output" in line or "sink-input" in line:
                schedule()
            stream.read_line_async(GLib.PRIORITY_DEFAULT, None, on_line)

        reader.read_line_async(GLib.PRIORITY_DEFAULT, None, on_line)
    except GLib.Error as error:
        log(f"pactl subscribe unavailable: {error.message}")
    emit()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, loop.quit)
    try:
        loop.run()
    finally:
        if proc:
            proc.force_exit()


def cmd_daemon(_args):
    from .daemon import run
    run()


def cmd_diagnostics(args):
    from .diagnostics import report
    print(report(unmask=args.unmask))


# ---- main ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(prog="omaiphone-ctl", description="OmaiPhone backend: iPhone calls, contacts, notifications and music over Bluetooth.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="show phone, call and audio state")
    p.add_argument("--json", action="store_true")
    p.add_argument("--mask", action="store_true", help="mask phone numbers")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("devices", help="list phones known to BlueZ")
    p.add_argument("--all", action="store_true", help="list all Bluetooth devices")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("pair", help="make this PC visible and pair an iPhone")
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(func=cmd_pair)

    p = sub.add_parser("phone-audio", help="let the iPhone play its sound through this PC (turns off when it leaves)")
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(func=cmd_phone_audio)
    sub.add_parser("forget", help="remove the saved iPhone from this PC so it can be paired again").set_defaults(func=cmd_forget)

    for name, func, text in (("connect", cmd_connect, "connect the paired iPhone (HFP)"),
                             ("disconnect", cmd_disconnect, "disconnect the iPhone")):
        p = sub.add_parser(name, help=text)
        p.add_argument("address", nargs="?")
        p.set_defaults(func=func)

    p = sub.add_parser("call", help="dial a number")
    p.add_argument("number", help="number to dial, or - to read one line from stdin")
    p.set_defaults(func=cmd_call)

    for name, func, text in (("answer", cmd_answer, "answer the incoming call"),
                             ("reject", cmd_reject, "reject the incoming call"),
                             ("hangup", cmd_hangup, "end the current call"),
                             ("redial", cmd_redial, "dial the last number dialed from this PC")):
        sub.add_parser(name, help=text).set_defaults(func=func)
    sub.add_parser("take", help="move a call running on the iPhone to the PC").set_defaults(func=cmd_take)

    p = sub.add_parser("tones", help="send DTMF tones during a call")
    p.add_argument("tones", help="digits to send, or - to read one line from stdin")
    p.set_defaults(func=cmd_tones)

    p = sub.add_parser("mute", help="mute the PC microphone for the call")
    p.add_argument("state", nargs="?", choices=["on", "off", "toggle"], default="toggle")
    p.set_defaults(func=cmd_mute)

    p = sub.add_parser("noise", help="WebRTC noise suppression + echo cancellation for calls")
    p.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    p.set_defaults(func=cmd_noise)

    p = sub.add_parser("ringtone", help="ring on the PC for incoming calls")
    p.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    p.add_argument("--file", help="custom ringtone (any format pw-play can read)")
    p.set_defaults(func=cmd_ringtone)

    p = sub.add_parser("notifications", help="desktop notification for incoming calls")
    p.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    p.set_defaults(func=cmd_notifications)

    p = sub.add_parser("mirror", help="show the iPhone's notifications on this PC (off until you turn it on)")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "on", "off", "list", "dismiss", "mute", "unmute", "popups"])
    p.add_argument("target", nargs="?", help="uid or 'all' for dismiss, app id for mute/unmute, on|off for popups")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_mirror)

    p = sub.add_parser("setting", help="turn a panel setting on or off")
    p.add_argument("key", choices=sorted(SETTINGS))
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(func=cmd_setting)

    p = sub.add_parser("media", help="control what is playing on the iPhone")
    p.add_argument("action", choices=sorted(ancs.MEDIA_COMMANDS))
    p.set_defaults(func=cmd_media)

    p = sub.add_parser("contacts", help="caller names from the iPhone phonebook (PBAP)")
    p.add_argument("action", nargs="?", choices=["status", "sync", "list", "lookup", "clear"], default="status")
    p.add_argument("number", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_contacts)

    p = sub.add_parser("history", help="recent and missed calls from the iPhone (PBAP)")
    p.add_argument("action", nargs="?", choices=["list", "sync", "seen"], default="list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("volume", help="set call volume on the phone (0-100)")
    p.add_argument("percent", type=int)
    p.set_defaults(func=cmd_volume)

    p = sub.add_parser("watch", help="stream JSON status lines (used by the Omarchy plugin)")
    p.add_argument("--mask", action="store_true")
    p.set_defaults(func=cmd_watch)

    sub.add_parser("daemon", help="run the background service (audio routing, notifications)").set_defaults(func=cmd_daemon)

    p = sub.add_parser("diagnostics", help="collect diagnostic information")
    p.add_argument("--unmask", action="store_true", help="do not mask phone numbers and addresses")
    p.set_defaults(func=cmd_diagnostics)
    return parser


ACTIONS = {"phone-audio", "take", "noise", "call", "redial", "answer", "reject", "hangup", "tones", "mute", "volume", "connect", "disconnect", "forget"}


def journal(message):
    """Log user actions to the journal (visible with: journalctl --user -t omaiphone)."""
    try:
        import syslog
        syslog.openlog("omaiphone", 0, syslog.LOG_USER)
        syslog.syslog(message)
    except OSError:
        pass


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command in ACTIONS and getattr(args, "state", None) != "status":
        detail = getattr(args, "state", None) or getattr(args, "percent", None)
        journal(f"action: {args.command}{' ' + str(detail) if detail is not None else ''}")
    try:
        args.func(args)
    except (UserError, phone.InvalidNumber, bluez.BluetoothError, TelephonyError, control.ControlError,
            RuntimeError) as error:
        print(f"omaiphone: {_clip(error, ERROR_MAX)}", file=sys.stderr)
        if args.command in ACTIONS:
            journal(f"action {args.command} failed: {error}")
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
