#!/usr/bin/env python3
"""Standalone HDMI slideshow for Raspberry Pi OS Lite."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import time
import secrets
from http.cookies import SimpleCookie, CookieError
import socket
import shutil
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import random
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

IMAGES = {".jpg", ".jpeg", ".png"}
MUSIC = {".mp3", ".m4a", ".ogg", ".flac", ".wav"}
DEFAULTS = {"seconds": 10, "shuffle": False, "music": ""}
SCREEN = {"rotation": 0, "fit": "fit", "volume": 80, "muted": False, "port": "auto", "audio": "auto"}
# What a saved value must look like before it is trusted after a restart.
SETTING_CHECKS = {"seconds": lambda v: type(v) is int and 1 <= v <= 3600,
                  "shuffle": lambda v: type(v) is bool, "music": lambda v: isinstance(v, str)}
SCREEN_CHECKS = {"rotation": lambda v: type(v) is int and v in (0, 90, 180, 270),
                 "fit": lambda v: v in ("fit", "fill", "stretch"),
                 "volume": lambda v: type(v) is int and 0 <= v <= 100,
                 "muted": lambda v: type(v) is bool,
                 "port": lambda v: isinstance(v, str), "audio": lambda v: isinstance(v, str)}
DEFAULT_PASSWORD = "image"
# The furthest time (2100-01-01) a picture can be scheduled for: beyond it the clock functions fail on some systems.
# The network helper refuses to set the clock past it too.
LAST_STAMP = 4102444800
# A player problem stays on the page for this many seconds after it was last seen.
TROUBLE_SHOWN = 120
PLAYERS = {"screen": "The picture player", "music": "The music player"}
LOCKED ="Too many wrong passwords or keys from this device. Try again in 15 minutes."
PAGE = Path(__file__).with_name("index.html")


def load_json(path, default, valid=lambda value: True):
    """Read a saved JSON file; a missing, damaged or unexpected file gives the default."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as error:
        logging.warning("Ignoring unreadable %s: %s", path.name, error)
        return default
    if not valid(value):
        logging.warning("Ignoring unexpected contents of %s", path.name)
        return default
    return value


def checked(saved, defaults, checks):
    return {**defaults, **{key: saved[key] for key in defaults if key in saved and checks[key](saved[key])}}


def file_version(path):
    stat = path.stat()
    return f"{stat.st_size:x}-{stat.st_mtime_ns:x}"


_clock = {"checked": None, "synced": None}


def clock_synced():
    """True or False once the system clock has (not) been set from the network; None when unknown."""
    now = time.monotonic()
    if _clock["checked"] is None or now - _clock["checked"] > 60:
        try:
            answer = subprocess.run(["timedatectl", "show", "--property=NTPSynchronized", "--value"],
                                    capture_output=True, text=True, timeout=3).stdout.strip()
            _clock["synced"] = {"yes": True, "no": False}.get(answer)
        except (OSError, subprocess.SubprocessError):
            _clock["synced"] = None
        _clock["checked"] = now
    return _clock["synced"]


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def mark_clock_set(root):
    """Remember that a device set the clock during this boot. The marker names the boot, so after a
    reboot, when the clock is wrong again, it no longer counts, while a restart of the player keeps it."""
    boot = boot_id()
    if boot:
        atomic_write(Path(root) / "clock-set", boot.encode())


def clock_set_this_boot(root):
    boot = boot_id()
    try:
        return bool(boot) and (Path(root) / "clock-set").read_text().strip() == boot
    except OSError:
        return False


def rtc_present():
    return Path("/sys/class/rtc/rtc0").exists()


def clock_state(root):
    """Why the clock can or cannot be believed: internet, unknown, device (set from a phone or computer
    since the Pi started), rtc (a clock module keeps the time) or unset (nothing says it is right)."""
    synced = clock_synced()
    if synced:
        return "internet"
    if synced is None:
        return "unknown"
    if clock_set_this_boot(root):
        return "device"
    return "rtc" if rtc_present() else "unset"


def display_outputs():
    return ["auto"] + [p.name.split("-", 1)[1] for p in sorted(Path("/sys/class/drm").glob("card*-HDMI-A-*"))]


def sound_outputs():
    outputs = {"auto": "System default", "off": "No sound"}
    for card in sorted(Path("/proc/asound").glob("card[0-9]*/id")):
        try:
            name = card.read_text().strip()
        except OSError:
            continue
        if "hdmi" in name.lower():
            outputs[f"alsa/hdmi:CARD={name},DEV=0"] = "The TV (through the HDMI cable)"
        else:
            outputs[f"alsa/plughw:CARD={name},DEV=0"] = name
    return outputs


def network_links(port):
    output = subprocess.check_output(["ip", "-j", "-4", "address", "show", "up", "scope", "global"], timeout=4)
    return [{"interface": interface["ifname"], "address": entry["local"], "prefix": entry["prefixlen"],
             "url": f"http://{entry['local']}:{port}/"}
            for interface in json.loads(output) for entry in interface.get("addr_info", [])
            if entry.get("family") == "inet" and entry.get("scope") == "global"]


def nm_lines(*args, escape=False):
    return subprocess.check_output(["nmcli", "-t", "-e", "yes" if escape else "no", *args],
                                   env={**os.environ, "LC_ALL": "C"}, text=True, timeout=6).splitlines()


def nm_split(line, count):
    """Split one line of nmcli's escaped terse output (-e yes) into its fields."""
    fields, current, escaped = [], [], False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":" and len(fields) < count - 1:
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields + [""] * (count - len(fields))


def connections(active_only=False):
    """NetworkManager's cable and Wi-Fi connections: (uuid, "wifi"/"cable", device or "", name)."""
    found = []
    for line in nm_lines("-f", "UUID,TYPE,DEVICE,NAME", "connection", "show", *(["--active"] if active_only else [])):
        fields = line.split(":", 3)
        if len(fields) == 4 and fields[1] in ("802-11-wireless", "802-3-ethernet"):
            uuid, kind, device, name = fields
            found.append((uuid, "wifi" if kind == "802-11-wireless" else "cable", "" if device == "--" else device, name))
    return found


def network_state(port):
    """Settings › Network: each connection that is up, its address now and what is saved for it."""
    links = network_links(port)
    conns = []
    for uuid, kind, device, name in connections(active_only=True):
        if not device:
            continue
        saved = dict(zip(("method", "addresses", "gateway", "dns"),
                         nm_lines("-g", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns", "connection", "show", uuid)))
        live = nm_lines("-g", "IP4.GATEWAY,IP4.DNS", "device", "show", device)
        link = next((item for item in links if item["interface"] == device), None)
        conns.append({"uuid": uuid, "kind": kind, "name": name, "device": device,
                      "method": "manual" if saved.get("method") == "manual" else "auto",
                      "saved": {key: saved.get(key, "") for key in ("addresses", "gateway", "dns")},
                      "now": {"address": link["address"] if link else "", "prefix": link["prefix"] if link else 24,
                              "gateway": live[0].strip() if live else "",
                              "dns": [d.strip() for row in live[1:] for d in row.split("|") if d.strip()]}})
    return conns


_countries = []


def countries():
    if not _countries:
        try:
            for line in Path("/usr/share/zoneinfo/iso3166.tab").read_text(encoding="utf-8").splitlines():
                code, _, name = line.partition("\t")
                if len(code) == 2 and not line.startswith("#"):
                    _countries.append({"code": code, "name": name.strip()})
        except OSError:
            pass
        _countries.sort(key=lambda c: c["name"])
    return _countries


def wifi_country():
    try:
        for word in Path("/proc/cmdline").read_text().split():
            if word.startswith("cfg80211.ieee80211_regdom="):
                return word.split("=", 1)[1].upper()[:2]
    except OSError:
        pass
    try:
        for line in subprocess.check_output(["iw", "reg", "get"], text=True, timeout=3).splitlines():
            if line.startswith("country ") and not line.startswith("country 00"):
                return line[8:10]
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def wifi_state():
    """Settings › Network › Wi-Fi: on or off, the network joined now and the saved ones."""
    radio = nm_lines("radio", "wifi") == ["enabled"]
    saved = []
    for uuid, kind, device, name in connections():
        if kind != "wifi":
            continue
        info = nm_lines("-g", "802-11-wireless.ssid,802-11-wireless.hidden", "connection", "show", uuid)
        saved.append({"uuid": uuid, "ssid": info[0] if info and info[0] else name,
                      "hidden": len(info) > 1 and info[1] == "yes", "active": bool(device)})
    current = None
    if radio:
        for line in nm_lines("-f", "ACTIVE,SSID,SIGNAL", "device", "wifi", "list", "--rescan", "no", escape=True):
            active, ssid, signal = nm_split(line, 3)
            if active == "yes":
                current = {"ssid": ssid, "signal": int(signal) if signal.isdigit() else 0}
                break
    return {"available": True, "radio": radio, "country": wifi_country(), "countries": countries(),
            "current": current, "saved": saved}


def wifi_networks():
    """The networks the last search found, strongest first; one entry per name."""
    found = {}
    for line in nm_lines("-f", "IN-USE,SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list", "--rescan", "no", escape=True):
        use, ssid, signal, security, freq = nm_split(line, 5)
        if not ssid:
            continue
        mhz = freq.split()[0] if freq.split() else ""
        security = "" if security.strip() == "--" else security.strip()
        item = {"ssid": ssid, "signal": int(signal) if signal.isdigit() else 0, "security": security,
                "secure": bool(security), "band": "5 GHz" if mhz.isdigit() and int(mhz) >= 4900 else "2.4 GHz",
                "current": use.strip() == "*"}
        old = found.get(ssid)
        if not old or item["current"] or (not old["current"] and item["signal"] > old["signal"]):
            found[ssid] = item
    return sorted(found.values(), key=lambda n: (not n["current"], -n["signal"]))


def network_action(request):
    if not isinstance(request, dict):
        raise ValueError("Invalid network request.")
    action, args = request.get("action"), request.get("args")
    counts = {"player-restart": (0,), "pi-reboot": (0,), "pi-shutdown": (0,), "time-sync": (0,), "wifi-scan": (0,),
              "wifi-up": (1,), "wifi-forget": (1,), "wifi-radio": (1,), "wifi-country": (1,), "set-time": (1,),
              "wifi-connect": (4,), "net-set": (2, 5), "net-keep": (0,)}
    if not isinstance(action, str) or action not in counts or not isinstance(args, list) or len(args) not in counts[action]:
        raise ValueError("Unknown network action.")
    if any(not isinstance(v, str) or len(v.encode()) > 256 or any(ord(c)<32 for c in v) for v in args):
        raise ValueError("Invalid network field.")
    if action == "net-set" and not any(uuid == args[0] and device for uuid, _, device, _ in connections(True)):
        raise ValueError("Select an active connection.")
    if not hasattr(socket, "AF_UNIX"):
        raise OSError("The network helper runs on the Raspberry Pi only.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(75)
        client.connect("/run/pi-slide-network.sock")
        client.sendall(("\n".join([action, *args])+"\n").encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as response:
            output = response.read(131072).decode(errors="replace").splitlines()
    if not output or output[-1] != "SLIDE_NET_OK":
        raise ValueError(next((line for line in reversed(output) if line and line != "SLIDE_NET_ERROR"),
                              "Network request could not be completed."))
    if action == "wifi-scan":
        return {"ok": True, "networks": wifi_networks()}
    if action in ("time-sync", "set-time"):
        _clock["checked"] = None
    return {"ok": True}


def pi_details(root):
    def read(path, default=""):
        try:
            return Path(path).read_text().strip().strip("\0")
        except OSError:
            return default
    mem = dict(line.split(":", 1) for line in read("/proc/meminfo").splitlines() if ":" in line)
    def mib(key):
        return int(mem.get(key, "0").split()[0]) // 1024
    space = shutil.disk_usage(root)
    temp = read("/sys/class/thermal/thermal_zone0/temp")
    return {"Player name": player_name(root),
            "Hostname": socket.gethostname(), "Model": read("/proc/device-tree/model", "Unknown"),
            "Operating system": next((v.split("=",1)[1].strip('"') for v in read("/etc/os-release").splitlines()
                                      if v.startswith("PRETTY_NAME=")), "Unknown"),
            "Pi time": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "Clock": {"internet": "Set from the internet", "unknown": "Unknown",
                      "device": "Set from a device since the Pi started (internet time takes over when it has internet)",
                      "rtc": "Kept by a clock module (internet time takes over when it has internet)",
                      "unset": "Not set yet: scheduled pictures are on hold until the clock is set"}[clock_state(root)],
            "Uptime": str(int(float(read("/proc/uptime", "0").split()[0])) // 60) + " minutes",
            "RAM": f"{mib('MemAvailable')} MiB available of {mib('MemTotal')} MiB",
            "Storage": f"{space.free / 2**30:.1f} GiB free of {space.total / 2**30:.1f} GiB",
            "CPU temperature": f"{int(temp)/1000:.1f} °C" if temp.isdigit() else "Unavailable"}


def valid_name(name, extensions):
    return (isinstance(name, str) and 0 < len(name.encode("utf-8")) <= 240
            and not name.startswith(".") and "/" not in name and "\\" not in name
            and all(ord(c) >= 32 and ord(c) != 127 for c in name)
            and Path(name).suffix.lower() in extensions)


def sync_directory(folder):
    # Make a rename survive a power cut. Windows cannot open folders, and needs no such step.
    if os.name == "posix":
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def finish_file(stream, tmp, path):
    """Flush a finished temporary file to the card, then put it in place."""
    stream.flush()
    os.fsync(stream.fileno())
    stream.close()
    tmp.replace(path)
    sync_directory(path.parent)


@contextmanager
def atomic_output(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".new-", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            yield stream
            finish_file(stream, tmp, path)
        finally:
            stream.close()
            tmp.unlink(missing_ok=True)


def atomic_write(path, data):
    with atomic_output(path) as stream:
        stream.write(data)


def clock_minutes(value):
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise ValueError("Choose a time in HH:MM format.")
    try:
        parsed = datetime.strptime(value, "%H:%M")
    except ValueError:
        raise ValueError("Choose a valid time.") from None
    return parsed.hour * 60 + parsed.minute


def windows_on(rule, day):
    if "times" not in rule:
        if day == date.fromtimestamp(rule["start"]):
            yield rule["start"], rule["end"]
        return
    if rule.get("date") and day.isoformat() != rule["date"]:
        return
    if rule["repeat"] == "days" and day.weekday() not in rule["days"]:
        return
    midnight = datetime.combine(day, datetime.min.time())
    for pair in rule["times"]:
        begin = clock_minutes(pair["start"])
        start = int((midnight + timedelta(minutes=begin)).timestamp())
        if pair["until"]:
            finish = clock_minutes(pair["until"])
            if finish < begin:
                finish += 1440
            end = int((midnight + timedelta(minutes=finish)).timestamp())
        else:
            end = start + rule["duration"]
        if end > start:
            yield start, end


def next_window(rule, now, allow_active):
    first = date.fromisoformat(rule["date"]) if rule["date"] else date.fromtimestamp(now) - timedelta(days=1)
    for offset in range(1 if rule["date"] else 10):
        for start, end in windows_on(rule, first + timedelta(days=offset)):
            if end > now and (allow_active or start > now):
                return start, end
    return None


def collides(left, right):
    def fixed(rule):
        if "times" not in rule:
            return date.fromtimestamp(rule["start"])
        return date.fromisoformat(rule["date"]) if rule["date"] else None
    anchor = fixed(left) or fixed(right) or date.today()
    # One full week and its overnight boundaries cover repeating rules.
    days = [anchor + timedelta(days=n) for n in range(-1, 9)]
    def intervals(rule):
        if "times" not in rule:
            return [(rule["start"], rule["end"])]
        return [interval for day in ([fixed(rule)] if fixed(rule) else days) for interval in windows_on(rule, day)]
    return any(a < d and c < b for a,b in intervals(left) for c,d in intervals(right))


def stored_slot(item):
    """Whether a schedule entry read back from the card is complete enough to use."""
    try:
        if not (isinstance(item["id"], str) and valid_name(item["picture"], IMAGES)
                and item["after"] in ("slides", "hold") and type(item["start"]) is int
                and type(item["end"]) is int and 0 < item["start"] <= LAST_STAMP and 0 < item["end"] <= LAST_STAMP):
            return False
        if "times" in item:
            if type(item["duration"]) is not int:
                return False
            for day in (date.fromtimestamp(item["start"]), date.today()):
                list(windows_on(item, day))
        return True
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


class Library:
    def __init__(self, root):
        self.root = Path(root)
        self.images = self.root / "images"
        self.music = self.root / "music"
        for folder in [self.images, self.music]:
            folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        # A damaged file (for example after a power cut) falls back to defaults instead of stopping playback.
        self.hidden_file = self.root / "hidden-pictures.json"
        self.hidden = frozenset(load_json(self.hidden_file, [], lambda v: isinstance(v, list)
                                          and all(isinstance(name, str) for name in v)))
        self.config = self.root / "settings.json"
        self.settings = checked(load_json(self.config, {}, lambda v: isinstance(v, dict)), DEFAULTS, SETTING_CHECKS)

        self.screen_file = self.root / "screen.json"
        self.screen = checked(load_json(self.screen_file, {}, lambda v: isinstance(v, dict)), SCREEN, SCREEN_CHECKS)
        self.mode = "slides"
        self.mode_day = date.today()
        self.selected = ""
        self.wake = threading.Event()
        self.trouble = {}  # player -> (what went wrong, when it was last seen)

        self.schedule_file = self.root / "schedule.json"
        saved = load_json(self.schedule_file, [], lambda v: isinstance(v, list))
        self.schedule = [item for item in saved if stored_slot(item)]
        if len(self.schedule) != len(saved):
            logging.warning("Ignoring %d damaged schedule entries", len(saved) - len(self.schedule))

    def note_trouble(self, player, message):
        """Remember that a player has a problem: the page shows it for a while, the log gets it once."""
        now = time.monotonic()
        with self.lock:
            before = self.trouble.get(player)
            if before is None or before[0] != message or now - before[1] > TROUBLE_SHOWN:
                logging.warning("%s", message)
            self.trouble[player] = (message, now)

    def problems(self):
        now = time.monotonic()
        with self.lock:
            return [message for message, seen in self.trouble.values() if now - seen < TROUBLE_SHOWN]

    def save_schedule(self, items):
        atomic_write(self.schedule_file, json.dumps(items).encode())
        self.schedule = items

    def add_slot(self, slot):
        if not isinstance(slot, dict):
            raise ValueError("Invalid schedule.")
        name, start, end, after = (slot.get(k) for k in ("picture", "start", "end", "after"))
        with self.lock:
            if not valid_name(name, IMAGES) or name not in self.files(self.images, IMAGES):
                raise ValueError("Select an available picture.")
            if after not in ("slides", "hold"):
                raise ValueError("Choose what happens after the end time.")
            item = dict(id=secrets.token_hex(8), picture=name, after=after)
            if "times" in slot:
                repeat = slot.get("repeat")
                if repeat not in ("daily", "today", "date", "days"):
                    raise ValueError("Choose when to play.")
                chosen_date = date.today().isoformat() if repeat == "today" else None
                if repeat == "date":
                    raw = slot.get("date")
                    if not isinstance(raw, str):
                        raise ValueError("Choose a date.")
                    try:
                        chosen = date.fromisoformat(raw)
                    except ValueError:
                        raise ValueError("Choose a valid date.") from None
                    if chosen.year >= 2100:
                        raise ValueError("Choose a date before the year 2100.")
                    chosen_date = chosen.isoformat()
                days = slot.get("days", []) if repeat == "days" else []
                if repeat == "days" and (not isinstance(days, list) or not days or
                        any(type(day) is not int or not 0 <= day <= 6 for day in days)):
                    raise ValueError("Select at least one weekday.")
                pairs = slot["times"]
                if not isinstance(pairs, list) or not 1 <= len(pairs) <= 96:
                    raise ValueError("Add between 1 and 96 start times.")
                times = []
                for pair in pairs:
                    if not isinstance(pair, dict):
                        raise ValueError("Invalid time.")
                    clock_minutes(pair.get("start"))
                    until = pair.get("until", "")
                    if until != "":
                        clock_minutes(until)
                    if until == pair["start"]:
                        raise ValueError("Start and end must differ.")
                    times.append({"start": pair["start"], "until": until})
                item.update(repeat=repeat, date=chosen_date, days=sorted(set(days)),
                            times=sorted(times, key=lambda t:t["start"]), duration=self.settings["seconds"])
                window = next_window(item, time.time(), False)
                if window is None:
                    raise ValueError("Choose a start time that is still ahead.")
                start, end = window
                if end > LAST_STAMP:
                    raise ValueError("Choose a date before the year 2100.")
                # Compare each new time against the others in the same rule.
                for i, pair in enumerate(times):
                    if i and collides(dict(item,times=[pair]),dict(item,times=times[:i])):
                        raise ValueError("These times overlap.")
            elif type(start) is not int or type(end) is not int or not time.time() < start < end <= LAST_STAMP:
                raise ValueError("Choose a future start and a later end time, before the year 2100.")
            item.update(start=start, end=end)
            if any(collides(item, other) for other in self.schedule):
                raise ValueError("This time overlaps another scheduled picture.")
            self.save_schedule(sorted([*self.schedule, item], key=lambda x: x["start"]))

    def clock_trusted(self):
        """Scheduled pictures may start only while the clock can be believed: the schedule is held, not
        changed, while the Pi has no internet time, no clock module and no device has set its clock."""
        return clock_state(self.root) != "unset"

    def tick_schedule(self, now):
        if not self.clock_trusted():
            return  # a wrong clock must not expire or move any entry
        with self.lock:
            remaining = []
            for item in self.schedule:
                if item["end"] <= now:
                    held = item["after"] == "hold" and date.fromtimestamp(item["end"]) == date.today()
                    self.mode = "selected" if held else "slides"
                    self.selected = item["picture"] if held else ""
                    self.mode_day = date.today()
                    if "times" in item:
                        window = next_window(item, now, True)
                        if window:
                            remaining.append(dict(item, start=window[0], end=window[1]))
                else:
                    remaining.append(item)
            if remaining != self.schedule:
                self.save_schedule(remaining)

    def agenda(self):
        with self.lock:
            return [{**slot, "local_start": time.strftime("%a %d %b %Y %H:%M", time.localtime(slot["start"])),
                     "local_end": time.strftime("%a %d %b %H:%M:%S", time.localtime(slot["end"]))}
                    for slot in sorted(self.schedule, key=lambda slot:slot["start"])]

    def active_slot(self):
        if not self.clock_trusted():
            return None  # held: the slideshow plays until the Pi knows the time
        now = time.time()
        return next((x for x in self.schedule if x["start"] <= now < x["end"]), None)

    def current_mode(self):
        with self.lock:
            if self.active_slot():
                return "scheduled"
            if self.mode_day != date.today():
                self.mode = "slides"
            return self.mode

    def change_screen(self, change):
        if not isinstance(change, dict) or len(change) != 1:
            raise ValueError("Choose one screen setting.")
        key, value = next(iter(change.items()))
        valid = ((key == "rotation" and type(value) is int and value in (0, 90, 180, 270))
                 or (key == "port" and value in display_outputs())
                 or (key == "audio" and isinstance(value, str) and value in sound_outputs())
                 or (key == "fit" and value in ("fit", "fill", "stretch"))
                 or (key == "volume" and type(value) is int and 0 <= value <= 100)
                 or (key == "muted" and type(value) is bool))
        if not valid:
            raise ValueError("Invalid screen setting.")
        with self.lock:
            updated = {**self.screen, key: value}
            atomic_write(self.screen_file, json.dumps(updated).encode())
            self.screen = updated

    def set_hidden(self, name, hidden):
        if not valid_name(name, IMAGES) or type(hidden) is not bool:
            raise ValueError("Invalid picture visibility.")
        with self.lock:
            path = self.images / name
            if not path.is_file() or path.is_symlink():
                raise ValueError("Picture unavailable.")
            updated = self.hidden | {name} if hidden else self.hidden - {name}
            if updated != self.hidden:
                atomic_write(self.hidden_file, json.dumps(sorted(updated)).encode())
                self.hidden = updated

    def player_command(self, command, player="screen"):
        """Send one command to a running mpv: the picture player ("screen") or the background music ("music")."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(self.root / f"{player}.sock"))
            client.sendall((json.dumps({"command": command, "request_id": 1}) + "\n").encode())
            with client.makefile("rb") as stream:
                for line in stream:
                    answer = json.loads(line)
                    if answer.get("request_id") == 1:
                        if answer.get("error") != "success":
                            raise ValueError("The player is not ready.")
                        return answer.get("data")
        raise ValueError("The player disconnected.")

    def files(self, directory, extensions):
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries if valid_name(entry.name, extensions)
                     and entry.is_file(follow_symlinks=False)]
        names.sort(key=lambda name: (name.casefold(), name))
        return names

    def save(self, settings):
        if not isinstance(settings, dict) or set(settings) != set(DEFAULTS):
            raise ValueError("Invalid settings.")
        if type(settings["seconds"]) is not int or not 1 <= settings["seconds"] <= 3600:
            raise ValueError("Choose between 1 and 3600 seconds.")
        if type(settings["shuffle"]) is not bool:
            raise ValueError("Invalid playback order.")
        song = settings["music"]
        if song != "" and (not valid_name(song, MUSIC) or song not in self.files(self.music, MUSIC)):
            raise ValueError("Select an available music file.")
        with self.lock:
            atomic_write(self.config, json.dumps(settings).encode())
            self.settings = settings.copy()


def stop_process(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class Playback:
    def __init__(self, library):
        self.library = library
        self.done = threading.Event()
        self.processes = {}
        self.keys = {}
        self.volume = None  # the volume the running music player has now

    def update(self, channel, signature, command):
        """Keep one mpv running for `command`; True when a new one was started."""
        proc = self.processes.get(channel)
        if command and proc is not None and proc.poll() is not None:
            self.library.note_trouble(channel, f"{PLAYERS[channel]} stopped on its own (exit code {proc.returncode}) and is being started again. "
                                      "A file may be damaged, or the screen or sound setting may not suit this TV.")
        if signature == self.keys.get(channel) and (not command or (proc and proc.poll() is None)):
            return False
        stop_process(proc)
        self.processes[channel] = None
        if command:
            args = ["mpv", "--no-config", "--no-terminal", "--no-input-default-bindings",
                    "--no-osc", "--load-scripts=no", "--cache=no", "--demuxer-max-bytes=1MiB",
                    "--demuxer-max-back-bytes=0"]
            try:
                self.processes[channel] = subprocess.Popen(args + command)
            except OSError as error:
                self.library.note_trouble(channel, f"{PLAYERS[channel]} could not start ({error.strerror or type(error).__name__}). Is mpv installed?")
                raise
        self.keys[channel] = signature
        return bool(command)

    def refresh(self):
        lib = self.library
        with lib.lock:
            settings = lib.settings.copy()
            screen = lib.screen.copy()
            mode = lib.current_mode()
            slot = lib.active_slot()
            selected = slot["picture"] if slot else lib.selected
            hidden = lib.hidden
        photos = lib.files(lib.images, IMAGES)
        if mode in ("selected", "scheduled") and selected not in photos:
            # The chosen picture is gone (deleted on the Pi): play the slideshow instead of a black screen.
            if mode == "selected":
                with lib.lock:
                    if lib.mode == "selected" and lib.selected == selected:
                        logging.warning("The chosen picture %s is gone; back to the slideshow", selected)
                        lib.mode, lib.selected = "slides", ""
            mode = "slides"
        if mode in ("selected", "scheduled"):
            photos = [selected]
        elif hidden:
            photos = [name for name in photos if name not in hidden]
        digest = hashlib.blake2b(digest_size=16)
        for name in photos:
            stat = (lib.images / name).stat()
            digest.update(os.fsencode(name))
            digest.update(f"\0{stat.st_size}:{stat.st_mtime_ns}\0".encode())
        key = (digest.digest(), settings["seconds"], settings["shuffle"], mode, screen["rotation"], screen["fit"], screen["port"])
        playlist = lib.root / "slideshow.m3u"
        if photos and key != self.keys.get("screen"):
            if settings["shuffle"]:
                random.shuffle(photos)
            directory = lib.images.resolve()
            with atomic_output(playlist) as stream:
                stream.write(b"#EXTM3U\n")
                for name in photos:
                    stream.write((str(directory / name) + "\n").encode())
        duration = settings["seconds"] if mode == "slides" else "inf"
        command = ["--vo=drm", "--vd-lavc-threads=1", "--no-audio", "--fullscreen",
                    "--loop-playlist=inf", f"--image-display-duration={duration}",
                    f"--input-ipc-server={lib.root / 'screen.sock'}",
                    f"--panscan={1 if screen['fit'] == 'fill' else 0}",
                    f"--keepaspect={'no' if screen['fit'] == 'stretch' else 'yes'}",
                    f"--playlist={playlist}"] if photos else []
        if command and screen["rotation"]:
            filters = {90: "transpose=clock", 180: "hflip,vflip", 270: "transpose=cclock"}
            command.insert(0, "--vf=lavfi=[" + filters[screen["rotation"]] + "]")
        if command and screen["port"] != "auto":
            command.insert(0, "--drm-connector=" + screen["port"])
        self.update("screen", key, command)
        song = lib.music / settings["music"]
        play_music = bool(mode == "slides" and screen["audio"] != "off" and not screen["muted"] and photos and valid_name(settings["music"], MUSIC) and song.is_file() and not song.is_symlink())
        song_key = None
        if play_music:
            stat = song.stat()
            # The volume is not part of the key: a new volume goes to the running player, the song keeps playing.
            song_key = (screen["audio"], song.name, stat.st_size, stat.st_mtime_ns)
        started = self.update("music", song_key,
                              ["--no-video", f"--audio-device={screen['audio']}", f"--volume={screen['volume']}",
                               f"--input-ipc-server={lib.root / 'music.sock'}", "--loop-file=inf", "--", str(song)]
                              if play_music else [])
        if not play_music:
            self.volume = None
        elif started:
            self.volume = screen["volume"]
        elif self.volume != screen["volume"]:
            try:
                lib.player_command(["set_property", "volume", screen["volume"]], "music")
                self.volume = screen["volume"]
            except (OSError, ValueError, AttributeError):
                pass  # the player is still starting: the next pass tries again

    def run(self):
        try:
            while not self.done.is_set():
                self.library.wake.clear()
                try:
                    self.library.tick_schedule(time.time())
                    self.refresh()
                except OSError as error:
                    logging.warning("Playback: %s", error)
                except Exception:
                    # Keep the TV playing: an unexpected error is logged and retried on the next pass.
                    logging.exception("Playback error; trying again shortly")
                now = time.time()
                with self.library.lock:
                    edges = [edge for slot in self.library.schedule for edge in (slot["start"], slot["end"]) if edge > now]
                self.library.wake.wait(min(5, min(edges)-now) if edges else 5)
        finally:
            for proc in self.processes.values():
                stop_process(proc)


class Thumbnails:
    """Small JPEG copies of the pictures for the control page, made by mpv one at a time."""
    WIDTH = 640

    def __init__(self, library):
        self.library = library
        self.folder = library.root / "thumbs"
        self.folder.mkdir(exist_ok=True)
        self.lock = threading.Lock()
        self.wanted = {}
        self.failed = set()
        self.worker = None
        self.disabled = shutil.which("mpv") is None
        if self.disabled:
            logging.warning("mpv is unavailable; the control page shows full pictures.")

    def path(self, name, version):
        key = hashlib.blake2b(f"{name}\0{version}".encode(), digest_size=12).hexdigest()
        return self.folder / (key + ".jpg")

    def get(self, name, version):
        """The finished thumbnail, or None after asking for one to be made."""
        target = self.path(name, version)
        if target.is_file():
            return target
        with self.lock:
            if not self.disabled and (name, version) not in self.failed:
                self.wanted[name] = version
                if self.worker is None:
                    self.worker = threading.Thread(target=self.work, name="thumbnails", daemon=True)
                    self.worker.start()
        return None

    def work(self):
        while True:
            with self.lock:
                if not self.wanted:
                    self.worker = None
                    break
                name, version = self.wanted.popitem()
            target = self.path(name, version)
            if target.is_file():
                continue
            try:
                self.make(self.library.images / name, target)
            except (OSError, subprocess.SubprocessError, StopIteration) as error:
                logging.warning("No thumbnail for %s: %s", name, type(error).__name__)
                with self.lock:
                    self.failed.add((name, version))
        self.prune()

    def make(self, source, target):
        with tempfile.TemporaryDirectory(dir=self.folder, prefix=".work-") as work:
            command = ["mpv", "--no-config", "--no-terminal", "--load-scripts=no", "--no-audio",
                       "--frames=1", "--vd-lavc-threads=1", "--vo=image", "--vo-image-format=jpg",
                       "--vo-image-jpeg-quality=80", f"--vo-image-outdir={work}",
                       f"--vf=lavfi=[scale={self.WIDTH}:-2]", "--", str(source)]
            if os.name == "posix" and shutil.which("nice"):
                command = ["nice", "-n", "15", *command]
            subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=60, check=True)
            output = next(Path(work).glob("*.jpg"))
            with output.open("rb+") as stream:
                os.fsync(stream.fileno())
            os.replace(output, target)

    def prune(self):
        """Remove thumbnails of pictures that were deleted or replaced."""
        try:
            keep = set()
            for name in self.library.files(self.library.images, IMAGES):
                try:
                    keep.add(self.path(name, file_version(self.library.images / name)).name)
                except OSError:
                    pass
            for old in self.folder.glob("*.jpg"):
                if old.name not in keep:
                    old.unlink(missing_ok=True)
        except OSError as error:
            logging.warning("Thumbnail cleanup: %s", error)


class Guard:
    """Slow down guessing: ten different wrong keys or passwords from one address lock it for 15 minutes."""
    LIMIT = 10
    WINDOW = 900

    def __init__(self):
        self.lock = threading.Lock()
        self.failures = {}

    def recent(self, client, now):
        seen = {k: t for k, t in self.failures.get(client, {}).items() if now - t < self.WINDOW}
        if seen:
            self.failures[client] = seen
        else:
            self.failures.pop(client, None)
        return seen

    def locked(self, client):
        with self.lock:
            return len(self.recent(client, time.monotonic())) >= self.LIMIT

    def fail(self, client, attempt):
        # The same wrong value counts once, so an old saved password in a forgotten tab locks nobody out.
        with self.lock:
            now = time.monotonic()
            self.recent(client, now)
            self.failures.setdefault(client, {}).setdefault(hashlib.sha256(attempt).digest(), now)


# The player's logo (a picture on a screen), also the browser tab's icon. Served without signing in.
ICON = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#7c5cff"/><stop offset="1" stop-color="#ff5c9a"/></linearGradient></defs>
<rect width="64" height="64" rx="14" fill="url(#g)"/><rect x="13" y="16" width="38" height="27" rx="3" fill="none" stroke="#fff" stroke-width="3.5"/>
<path d="M18 39l9-10 7 7 4-4 8 7z" fill="#fff"/><circle cx="41" cy="23.5" r="3" fill="#fff"/>
<path d="M26 49h12" stroke="#fff" stroke-width="3.5" stroke-linecap="round"/></svg>"""

COOKIE_DAYS = 30
# The most of a refused upload that is read and thrown away: a little more than the largest upload allowed.
DISCARD_LIMIT = 160 * 1024**2


def cookie(name, value, same_site="Strict"):
    age = COOKIE_DAYS * 86400 if value else 0
    return f"{name}={value}; Path=/; HttpOnly; SameSite={same_site}; Max-Age={age}"


class Handler(BaseHTTPRequestHandler):
    # A connection that sends nothing is dropped after `timeout` seconds. Once the request headers are in,
    # the pause allowed between pieces of an upload is `body_timeout`.
    timeout = 10
    body_timeout = 30
    has_worker = False

    def parse_request(self):
        parsed = super().parse_request()
        if parsed and not self.has_worker:
            # Only a connection that sent a real request waits for a worker, so idle connections never use one up.
            self.connection.settimeout(self.body_timeout)
            self.server.workers.acquire()
            self.has_worker = True
        return parsed

    def finish(self):
        try:
            super().finish()
        finally:
            if self.has_worker:
                self.has_worker = False
                self.server.workers.release()

    def discard_body(self, length):
        """Read and drop an upload that is being refused, so the browser can read why instead of seeing a reset."""
        remaining = min(max(length, 0), DISCARD_LIMIT)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def log_request(self, code="-", size="-"):
        # Access URLs contain the remote key. Log the route only.
        self.log_message("%s %s %s", self.command, self.path.split("?", 1)[0], code)

    def reply(self, code, data, content_type="application/json", cookies=()):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(code)
        for line in cookies:
            self.send_header("Set-Cookie", line)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location, cookies=()):
        self.send_response(303)
        self.send_header("Location", location)
        for line in cookies:
            self.send_header("Set-Cookie", line)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def host_allowed(self):
        # Refuse other domain names, so a web page cannot reach the player through DNS rebinding.
        host = self.headers.get("Host")
        if not host:
            return True
        try:
            name = urlsplit("//" + host).hostname
        except ValueError:
            return False
        if not name:
            return False
        name = name.rstrip(".")
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        own = socket.gethostname().lower()
        return name in {"localhost", own, own + ".local", *self.server.extra_hosts}

    def cookies(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            jar = SimpleCookie()
        return jar

    def session_cookie(self):
        """The cookie that keeps this browser signed in: its own session if that is still valid, else a new one."""
        jar = self.cookies()
        token = jar["bk_session"].value if "bk_session" in jar else ""
        if not (token and self.server.session_valid(token)):
            token = self.server.new_session()
        return cookie("bk_session", token)

    def access(self):
        """Who is asking: "admin" (password), "remote" (remote key) or None."""
        self.blocked = False
        jar = self.cookies()
        def has(name, value):
            return name in jar and secrets.compare_digest(jar[name].value.encode(), value.encode())
        if "bk_session" in jar and self.server.session_valid(jar["bk_session"].value):
            return "admin"
        given = self.headers.get("Authorization", "").encode()
        if given:
            client = self.client_address[0]
            if self.server.guard.locked(client):
                self.blocked = True
            elif hmac.compare_digest(hashlib.sha256(given).digest(), self.server.auth_digest):
                return "admin"
            else:
                self.server.guard.fail(client, given)
        if has("bk_remote", self.server.remote_session):
            return "remote"
        return None

    def authorized(self, need="admin"):
        # No browser password box: the page shows its own sign-in card when an answer is 401.
        self.role = self.access()
        if self.role == "admin" or self.role == need:
            return True
        if self.blocked:
            self.reply(429, {"error": LOCKED})
        elif self.role == "remote":
            self.reply(403, {"error": "The remote key cannot change this. Sign in with the player password."})
        else:
            self.reply(401, {"error": "Sign in first."})
        return False

    def sign_in(self, route, length):
        """POST /login (the password: the full page) or /remote-login (the remote key: the phone remote)."""
        if not 0 < length <= 512:
            return self.reply(400, {"error": "Invalid sign-in."})
        data = json.loads(self.rfile.read(length))
        field = "password" if route == "/login" else "key"
        given = data.get(field) if isinstance(data, dict) else None
        if not isinstance(given, str) or not given:
            return self.reply(400, {"error": "Type the " + ("password." if field == "password" else "remote key.")})
        client = self.client_address[0]
        if self.server.guard.locked(client):
            return self.reply(429, {"error": LOCKED})
        if field == "password":
            ok = hmac.compare_digest(password_digest(given), self.server.auth_digest)
        else:
            ok = hmac.compare_digest(given.encode(), self.server.remote_key.encode())
        if not ok:
            self.server.guard.fail(client, given.encode())
            return self.reply(403, {"error": "That password is not right." if field == "password"
                                    else "That key is not right."})
        line = (cookie("bk_session", self.server.new_session()) if field == "password"
                else cookie("bk_remote", self.server.remote_session, "Lax"))
        self.reply(200, {"ok": True}, cookies=[line])

    def address_after(self, request):
        """Where the Pi will answer after a network change: the fixed address, or its address now."""
        args = request.get("args")
        if not isinstance(args, list) or len(args) not in (2, 5) or not all(isinstance(a, str) for a in args):
            return None
        method = "manual" if args[1] == "manual" else "auto"
        if method == "manual" and len(args) == 5:
            address = args[2].split("/")[0]
        else:
            device = next((d for uuid, _, d, _ in connections(True) if uuid == args[0]), "")
            address = next((link["address"] for link in network_links(self.server.server_port)
                            if link["interface"] == device), "")
        try:
            ipaddress.IPv4Address(address)
        except ValueError:
            address = urlsplit("//" + self.headers.get("Host", "")).hostname or ""
        return {"uuid": args[0], "method": method, "address": address} if address else None

    def follow_link(self, token):
        """One-time link to the Pi's new address after a network change: it signs that page in."""
        with self.server.library.lock:
            expiry = self.server.follow.pop(token, 0)
            self.server.follow = {t: e for t, e in self.server.follow.items() if e > time.monotonic()}
        if expiry > time.monotonic():
            return self.redirect("/", [cookie("bk_session", self.server.new_session())])
        self.server.guard.fail(self.client_address[0], token.encode())
        self.redirect("/")

    def key_ok(self, candidate):
        """Check a remote key: True, False, or None while this address is locked out."""
        client = self.client_address[0]
        if self.server.guard.locked(client):
            return None
        if hmac.compare_digest(candidate.encode(), self.server.remote_key.encode()):
            return True
        self.server.guard.fail(client, candidate.encode())
        return False

    def send_picture(self, name, query):
        lib = self.server.library
        path = lib.images / name
        if not valid_name(name, IMAGES) or path.is_symlink() or not path.is_file():
            return self.reply(404, {})
        try:
            version = file_version(path)
            source, kind = path, "full"
            if query.get("size") == ["thumb"]:
                thumb = self.server.thumbnails.get(name, version)
                if thumb:
                    source, kind = thumb, "thumb"
            tag = f'"{version}-{kind}"'
            # A versioned address never changes. A thumbnail still being made is fetched again later.
            lasting = query.get("v") == [version] and (kind == "thumb" or query.get("size") != ["thumb"])
            cache = "private, max-age=31536000, immutable" if lasting else "private, no-cache"
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return
            with source.open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if kind == "full" and name.lower().endswith(".png")
                                 else "image/jpeg")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache)
                self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, 65536)
        except FileNotFoundError:
            self.reply(404, {})

    def do_GET(self):
        if not self.host_allowed():
            return self.reply(403, {"error": "Open the player by its IP address or hostname."})
        target = urlsplit(self.path)
        query = parse_qs(target.query, keep_blank_values=True)
        if target.path in ("/api/next", "/api/prev", "/api/playpause"):
            ok = self.key_ok(self.headers.get("X-Key", query.get("k", [""])[0]))
            if ok is None:
                return self.reply(429, {"error": LOCKED})
            if not ok:
                return self.reply(403, {"error":"Invalid remote key."})
            lib = self.server.library
            if lib.current_mode() != "slides":
                return self.reply(409, {"error":"Select Slideshow first."})
            try:
                if target.path == "/api/playpause":
                    lib.player_command(["cycle", "pause"])
                else:
                    pos = lib.player_command(["get_property", "playlist-pos"])
                    count = lib.player_command(["get_property", "playlist-count"])
                    if not count or pos is None:
                        raise ValueError("No pictures playing.")
                    lib.player_command(["set_property", "playlist-pos", (pos + (1 if target.path.endswith("next") else -1)) % count])
            except (OSError, ValueError, AttributeError):
                return self.reply(409, {"error":"The player is not ready."})
            return self.reply(200, {"ok":True})
        route = target.path
        if route == "/phone":
            # The phone remote lives at /phone/: send a link typed without the slash there, keeping the key.
            return self.redirect("/phone/" + ("?" + target.query if target.query else ""))
        if route in ("/", "/phone/") and "k" in query:
            # A link or QR code with the remote key: remembered by this browser, then the address without it.
            # The key opens the phone remote; the full page also asks for the password.
            ok = self.key_ok(query["k"][0])
            if ok is None:
                return self.redirect("/phone/#locked")
            if not ok:
                return self.redirect("/phone/#wrong-key")
            return self.redirect(route, [cookie("bk_remote", self.server.remote_session, "Lax")])
        if route == "/" and "follow" in query:
            return self.follow_link(query["follow"][0])
        if route in ("/", "/phone/"):
            # The page holds no secrets: it asks for the password or key itself.
            return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if route == "/icon.svg":
            return self.reply(200, ICON, "image/svg+xml")
        remote_ok = route in ("/state", "/now") or route.startswith("/picture/")
        if not self.authorized("remote" if remote_ok else "admin"):
            return
        lib = self.server.library
        if route.startswith("/picture/"):
            self.send_picture(unquote(route[len("/picture/"):]), query)
        elif route in ("/network", "/wifi"):
            try:
                if route == "/wifi":
                    return self.reply(200, wifi_state())
                return self.reply(200, {"available": True, "conns": network_state(self.server.server_port),
                                        "pending": self.server.pending()})
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                logging.warning("Network details unavailable: %s", type(error).__name__)
                return self.reply(200, {"available": False, "why": "NetworkManager is not available here: "
                                        "the network is set on the Raspberry Pi."})
        elif route == "/remote" or route.startswith("/network/qr/"):
            try:
                links = network_links(self.server.server_port)
            except (OSError, subprocess.SubprocessError, ValueError):
                links = None
            if route == "/remote":
                # Without the network list the key is still shown, so it can be typed on a phone.
                return self.reply(200, {"key": self.server.remote_key, "links": links or []})
            try:
                if links is None:
                    raise OSError("No network list.")
                address = route[len("/network/qr/"):]
                link = next((item for item in links if item["address"] == address), None)
                if not link:
                    return self.reply(404, {"error": "Refresh to select an active network."})
                # The full page asks for the password, so only the phone remote link carries the key.
                url = link["url"] + ("phone/?k=" + self.server.remote_key if query.get("view") == ["phone"] else "")
                png = subprocess.check_output(["qrencode", "-o", "-", "-t", "PNG", "-l", "M",
                                               "-m", "4", "-s", "8"], input=url.encode(), timeout=4)
                self.reply(200, png, "image/png")
            except (OSError, subprocess.SubprocessError, ValueError):
                self.reply(503, {"error": "Network information or QR generation is unavailable."})
        elif route == "/pi":
            self.reply(200, pi_details(lib.root))
        elif route == "/agenda":
            self.reply(200, {"items":lib.agenda(), "now":time.time()})
        elif route == "/now":
            paused = False
            try:
                current = Path(lib.player_command(["get_property", "path"]) or "").name
                paused = bool(lib.player_command(["get_property", "pause"]))
            except (OSError, ValueError, AttributeError):
                current = ""
            with lib.lock:
                upcoming = min(lib.schedule, key=lambda x:x["start"], default=None)
                summary = None if upcoming is None else {
                    "picture":upcoming["picture"], "active":upcoming is lib.active_slot(),
                    "when":time.strftime("%a %d %b %H:%M %Z",time.localtime(upcoming["start"]))}
            self.reply(200, {"picture": current if valid_name(current, IMAGES) else "", "mode": lib.current_mode(),
                             "paused": paused, "upcoming":summary, "time": time.time(), "problems": lib.problems(),
                             "clock_trusted": lib.clock_trusted()})
        elif route == "/state":
            images = lib.files(lib.images, IMAGES)
            versions = {}
            for name in images:
                try:
                    versions[name] = file_version(lib.images / name)
                except OSError:
                    pass
            admin = self.role == "admin"
            with lib.lock:
                self.reply(200, {"settings": lib.settings.copy(), "screen": lib.screen, "mode": lib.current_mode(), "schedule": lib.agenda(), "pi_zone": time.strftime("%Z"),
                           "ports": display_outputs(), "outputs": sound_outputs(),
                           "images": images, "versions": versions, "hidden": sorted(lib.hidden),
                           "music": lib.files(lib.music, MUSIC), "clock_synced": clock_synced(), "time": time.time(),
                           "problems": lib.problems(), "clock_trusted": lib.clock_trusted(), "role": self.role, "name": player_name(lib.root),
                           "net_pending": self.server.pending() if admin else None,
                           "default_password": admin and hmac.compare_digest(
                               self.server.auth_digest, password_digest(DEFAULT_PASSWORD))})
        else:
            self.reply(404, {})

    def do_POST(self):
        if not self.host_allowed():
            return self.reply(403, {"error": "Open the player by its IP address or hostname."})
        route = urlsplit(self.path).path
        if self.headers.get("X-Slideshow") != "1":
            return self.reply(403, {"error": "Invalid request."})
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if route in ("/login", "/remote-login"):
                return self.sign_in(route, length)
            if route == "/logout":
                jar = self.cookies()
                if "bk_session" in jar:
                    self.server.end_session(jar["bk_session"].value)  # ends this browser's session on the Pi too
                return self.reply(200, {"ok": True}, cookies=[cookie("bk_session", ""), cookie("bk_remote", "", "Lax")])
        except (ValueError, UnicodeError) as error:
            return self.reply(400, {"error": str(error)})
        # With the remote key a phone may change what is shown, mute it, and set the clock when the Pi has no
        # internet time. Everything else needs the password.
        remote_ok = route.startswith(("/show/", "/show-picture/")) or route in ("/screen", "/clock")
        if not self.authorized("remote" if remote_ok else "admin"):
            return
        lib = self.server.library
        try:
            if route == "/clock":
                if not 0 < length <= 64:
                    raise ValueError("Invalid time.")
                seconds = json.loads(self.rfile.read(length))
                if type(seconds) is not int:
                    raise ValueError("Invalid time.")
                if self.role != "admin" and clock_synced():
                    return self.reply(409, {"error": "The Pi already has internet time."})
                try:
                    result = network_action({"action": "set-time", "args": [str(seconds)]})
                except (OSError, subprocess.SubprocessError):
                    return self.reply(503, {"error": "The clock can only be set on the Raspberry Pi."})
                mark_clock_set(lib.root)  # scheduled pictures may start again
                lib.wake.set()
                return self.reply(200, result)
            if route == "/remote-key":
                if not 0 < length <= 128:
                    raise ValueError("Invalid key request.")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Invalid key request.")
                key = secrets.token_hex(8) if data == {"random": True} else data.get("key")
                if not isinstance(key, str) or not key.isascii() or not key.isalnum() or not 4 <= len(key) <= 20:
                    raise ValueError("Use 4 to 20 letters or numbers, so the key works in links.")
                with lib.lock:
                    if key != self.server.remote_key:
                        save_remote_key(self.server, key)
                    return self.reply(200, {"key":key}, cookies=[self.session_cookie()])
            if route == "/player-name":
                if not 0 < length <= 256:
                    raise ValueError("Invalid player name.")
                name = json.loads(self.rfile.read(length))
                if not isinstance(name,str) or not name.strip() or len(name)>40 or not name.isprintable():
                    raise ValueError("Enter a name of up to 40 printable characters.")
                atomic_write(lib.root / "player-name", name.strip().encode())
                return self.reply(200, {"ok": True})
            if route in ("/password", "/schedule"):
                if not 0 < length <= 2048:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(length))
                if route == "/schedule":
                    lib.add_slot(data)
                    lib.wake.set()
                    return self.reply(200, {"ok": True})
                with lib.lock:
                    if not isinstance(data, dict) or not isinstance(data.get("current"), str) or not hmac.compare_digest(password_digest(data["current"]), self.server.auth_digest):
                        raise ValueError("Current password is incorrect.")
                    new = data.get("password")
                    if not isinstance(new, str) or not 1 <= len(new.encode()) <= 128 or new.strip() != new or not new.isprintable():
                        raise ValueError("Enter a printable password up to 128 bytes without leading or trailing spaces.")
                    atomic_write(lib.root / "admin-password", new.encode())
                    set_login(self.server, new)
                    save_remote_key(self.server, secrets.token_hex(8))
                    return self.reply(200, {"ok": True}, cookies=[self.session_cookie()])
            if route.startswith("/cancel-slot/"):
                with lib.lock:
                    lib.save_schedule([x for x in lib.schedule if x["id"] != route.split("/")[-1]])
                lib.wake.set()
                return self.reply(200, {"ok": True})
            if (route.startswith("/show/") or route.startswith("/show-picture/")) and lib.current_mode() == "scheduled":
                raise ValueError("Cancel the active schedule first to change playback.")
            if route == "/network/action":
                if not 0 < length <= 4096:
                    raise ValueError("Invalid network request size.")
                request = json.loads(self.rfile.read(length))
                try:
                    going = self.address_after(request) if isinstance(request, dict) and request.get("action") == "net-set" else None
                    result = network_action(request)
                except (OSError, subprocess.SubprocessError) as error:
                    logging.warning("Network helper unavailable: %s", type(error).__name__)
                    return self.reply(503, {"error": "NetworkManager or the network helper is unavailable."})
                if request.get("action") in ("time-sync", "set-time"):
                    # Only a time that a device gave counts here. "Sync time now" succeeds even when no internet
                    # time came, so it must not make the clock trusted: timedatectl says if it worked (the answer
                    # is asked for again at once, see network_action).
                    if request["action"] == "set-time":
                        mark_clock_set(lib.root)
                    lib.wake.set()
                if going:
                    # The page waits for the Pi at its new address, then opens there signed in, once.
                    token = secrets.token_urlsafe(24)
                    with lib.lock:
                        self.server.net_pending = {**going, "until": time.monotonic() + 180}
                        self.server.follow[token] = time.monotonic() + 300
                    result.update(goTo=f"http://{going['address']}:{self.server.server_port}/", follow=token)
                elif request.get("action") == "net-keep":
                    self.server.net_pending = None
                return self.reply(200, result)
            if route == "/settings":
                if not 0 < length <= 4096:
                    raise ValueError("Invalid settings size.")
                lib.save(json.loads(self.rfile.read(length)))
            elif route.startswith("/visibility/"):
                if not 0 < length <= 16:
                    raise ValueError("Invalid visibility value.")
                lib.set_hidden(unquote(route[len("/visibility/"):]), json.loads(self.rfile.read(length)))
            elif route == "/screen" and 0 < length <= 4096:
                change = json.loads(self.rfile.read(length))
                if self.role != "admin" and (not isinstance(change, dict) or set(change) != {"muted"}):
                    return self.reply(403, {"error": "The remote key can only mute. Sign in with the player password."})
                lib.change_screen(change)
            elif route.startswith("/show-picture/"):
                name = unquote(route[len("/show-picture/"):])
                if not valid_name(name, IMAGES) or name not in lib.files(lib.images, IMAGES):
                    raise ValueError("Picture unavailable.")
                with lib.lock:
                    lib.mode, lib.mode_day, lib.selected = "selected", date.today(), name
            elif route.startswith("/show/"):
                mode = route.split("/")[-1]
                if mode in ("pause", "play"):
                    if lib.current_mode() != "slides":
                        raise ValueError("Select Slideshow first.")
                    try:
                        lib.player_command(["set_property", "pause", mode == "pause"])
                    except (OSError, AttributeError):
                        raise ValueError("The slideshow is not ready.")
                elif mode in ("previous", "next"):
                    if lib.current_mode() != "slides":
                        raise ValueError("Select Slideshow first.")
                    try:
                        pos = lib.player_command(["get_property", "playlist-pos"])
                        count = lib.player_command(["get_property", "playlist-count"])
                        if not count or pos is None:
                            raise ValueError("The slideshow is not ready.")
                        lib.player_command(["set_property", "playlist-pos", (pos + (1 if mode == "next" else -1)) % count])
                    except (OSError, AttributeError):
                        raise ValueError("The slideshow is not ready.")
                elif mode == "slides":
                    with lib.lock:
                        lib.mode, lib.mode_day = mode, date.today()
                else:
                    raise ValueError("Unknown display mode.")
            elif route.startswith("/delete/"):
                name = unquote(route[len("/delete/"):])
                path = lib.images / name
                if not valid_name(name, IMAGES) or path.is_symlink() or not path.is_file():
                    raise ValueError("Picture unavailable.")
                with lib.lock:
                    if any(x["picture"] == name for x in lib.schedule):
                        raise ValueError("Cancel this picture’s schedule before deleting it.")
                    if name in lib.hidden:
                        lib.set_hidden(name, False)
                    path.unlink()
                    if lib.mode == "selected" and lib.selected == name:
                        lib.mode = "slides"
            elif route.startswith("/delete-music/"):
                name = unquote(route[len("/delete-music/"):])
                path = lib.music / name
                if not valid_name(name, MUSIC) or path.is_symlink() or not path.is_file():
                    raise ValueError("Music file unavailable.")
                with lib.lock:
                    path.unlink()
                    if lib.settings["music"] == name:
                        lib.save({**lib.settings, "music": ""})  # the chosen track is gone: the music stops
            elif route.startswith("/upload/"):
                _, _, kind, encoded = route.split("/", 3)
                name = unquote(encoded)
                targets = {"images": (lib.images, IMAGES, 32), "music": (lib.music, MUSIC, 128)}
                if kind not in targets:
                    raise ValueError("Unknown collection.")
                directory, extensions, limit = targets[kind]
                refusal = ("Unsupported file name or type." if not valid_name(name, extensions)
                           else "The file is empty." if length == 0
                           else f"The file is larger than {limit} MiB." if length > limit * 1024**2
                           else "Invalid upload." if length < 0 else "")
                if refusal:
                    self.discard_body(length)
                    raise ValueError(refusal)
                with tempfile.NamedTemporaryFile(dir=directory, prefix=".upload-", delete=False) as out:
                    tmp = Path(out.name)
                    try:
                        remaining = length
                        while remaining:
                            chunk = self.rfile.read(min(65536, remaining))
                            if not chunk:
                                raise ValueError("Upload interrupted.")
                            out.write(chunk)
                            remaining -= len(chunk)
                        finish_file(out, tmp, directory / name)
                    finally:
                        tmp.unlink(missing_ok=True)
                if kind == "images":
                    self.server.thumbnails.get(name, file_version(directory / name))
            else:
                return self.reply(404, {})
            lib.wake.set()
            self.reply(200, {"ok": True})
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
        except OSError as error:
            logging.warning("Write failed: %s", error)
            self.reply(500, {"error": "Write failed. Check free space and permissions."})


class ControlServer(ThreadingHTTPServer):
    # Every connection gets its own cheap thread, up to CONNECTIONS at once (more are dropped), so a silent or
    # slow connection can never hold up the accept loop. Only requests being served count against WORKERS,
    # which leaves space for a control request while a browser is uploading (see Handler.parse_request).
    CONNECTIONS = 16
    WORKERS = 2

    def __init__(self, address, handler):
        self.connections = threading.BoundedSemaphore(self.CONNECTIONS)
        self.workers = threading.BoundedSemaphore(self.WORKERS)
        self.sessions = []
        self.session_lock = threading.Lock()
        super().__init__(address, handler)

    # Signed-in browsers. Each sign-in gets its own random token, so signing out ends that browser's session on
    # the Pi as well as in the browser. Only a hash of each token is kept, with a mark of the password it was made
    # under: a password changed by hand in the password file ends them all.
    SESSION_LIMIT = 64  # the oldest session is signed out first

    def session_mark(self):
        return hashlib.sha256(b"sessions" + self.auth_digest).hexdigest()

    def load_sessions(self):
        saved = load_json(self.library.root / "sessions.json", {}, lambda v: isinstance(v, dict)
                          and isinstance(v.get("ids"), list) and all(isinstance(i, str) for i in v["ids"]))
        self.sessions = saved["ids"][-self.SESSION_LIMIT:] if saved.get("mark") == self.session_mark() else []

    def save_sessions(self):
        try:
            atomic_write(self.library.root / "sessions.json",
                         json.dumps({"mark": self.session_mark(), "ids": self.sessions}).encode())
        except OSError as error:
            logging.warning("Could not save the signed-in browsers (they stay signed in until a restart): %s", error)

    def new_session(self):
        token = secrets.token_urlsafe(24)
        with self.session_lock:
            self.sessions = [*self.sessions, session_id(token)][-self.SESSION_LIMIT:]
            self.save_sessions()
        return token

    def session_valid(self, token):
        return session_id(token) in self.sessions

    def end_session(self, token):
        with self.session_lock:
            if session_id(token) in self.sessions:
                self.sessions = [i for i in self.sessions if i != session_id(token)]
                self.save_sessions()

    def end_all_sessions(self):
        with self.session_lock:
            self.sessions = []
            self.save_sessions()

    def process_request(self, request, address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.connections.release()

    def pending(self):
        """A network change waiting to be kept: its new address and the seconds left before it is undone."""
        change = self.net_pending
        if change and change["until"] > time.monotonic():
            return {"method": change["method"], "address": change["address"],
                    "left": int(change["until"] - time.monotonic())}
        self.net_pending = None
        return None


def player_name(root):
    try:
        return (root / "player-name").read_text(encoding="utf-8").strip() or socket.gethostname()
    except (OSError, UnicodeError):
        return socket.gethostname()


def password_digest(password):
    return hashlib.sha256(b"Basic " + base64.b64encode(("image:" + password).encode())).digest()


def session_id(token):
    return hashlib.sha256(token.encode()).hexdigest()


def save_remote_key(server, key):
    """A new remote key (and password change) ends the remote sessions and every signed-in browser."""
    seed = secrets.token_hex(32)
    atomic_write(server.library.root / "remote-access.json", json.dumps({"key":key,"seed":seed}).encode())
    apply_remote_key(server, key, seed)
    server.end_all_sessions()


def apply_remote_key(server, key, seed):
    secret = bytes.fromhex(seed)
    server.remote_key = key
    server.remote_session = hmac.new(secret, b"remote-session"+server.auth_digest, "sha256").hexdigest()


def set_login(server, password):
    server.auth_digest = password_digest(password)
    access = load_json(server.library.root / "remote-access.json", None,
                       lambda v: isinstance(v, dict) and isinstance(v.get("key"), str) and isinstance(v.get("seed"), str))
    try:
        if access:
            return apply_remote_key(server, access["key"], access["seed"])
    except ValueError:
        logging.warning("Ignoring a damaged remote key; a new one was made.")
    save_remote_key(server, secrets.token_hex(8))


def new_password():
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(3))


def load_password(root):
    """The web password; a missing or empty file gets a new random one."""
    secret = root / "admin-password"
    try:
        password = secret.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        password = ""
    except UnicodeError:
        logging.warning("admin-password is damaged.")
        password = ""
    if not password:
        password = new_password()
        atomic_write(secret, password.encode())
        logging.warning("Created a new web password. Read it with: sudo cat %s", secret)
    return password


def make_server(address, library, password):
    server = ControlServer(address, Handler)
    server.library = library
    server.guard = Guard()
    server.thumbnails = Thumbnails(library)
    server.net_pending = None
    server.follow = {}
    try:
        lines = (library.root / "allowed-hosts").read_text(encoding="utf-8").split()
    except (OSError, UnicodeError):
        lines = []
    server.extra_hosts = {line.strip().lower().rstrip(".") for line in lines if line.strip()}
    set_login(server, password)
    server.load_sessions()
    return server


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("/var/lib/pi-zero-slideshow"))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--web-only", action="store_true", help="Run the control page without HDMI playback")
    args = parser.parse_args()
    lib = Library(args.data.resolve())
    server = make_server((args.host, args.port), lib, load_password(lib.root))
    playback = Playback(lib)
    thread = threading.Thread(target=playback.run, daemon=True)
    if not args.web_only:
        thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        playback.done.set()
        if thread.is_alive():
            thread.join(8)
        server.server_close()
