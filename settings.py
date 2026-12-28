"""
Settings, paths, logging and the tapo_devices.json / .env files.
"""

import json
import logging
import logging.handlers
import os
import sys
import threading
import time

from dotenv import load_dotenv

import capture
import discovery
import letterbox
from color import (
    COLUMN_BLEND,
    COLUMN_EDGES,
    COLUMN_OVERLAP,
    COLUMN_SPREAD,
    COLUMN_TRAIL_S,
    DARK_BOOST_MAX,
    DEFAULT_COLOR_WEIGHTING,
    DEFAULT_MODE,
    MAX_BRIGHTNESS_MIN,
    MIN_BRIGHTNESS_MAX,
    normalize_color_weighting,
    normalize_mode,
    normalize_smoothing,
)
from music import (
    DEFAULT_EFFECT,
    DEFAULT_PALETTE,
    normalize_effect,
    normalize_palette,
)
from xmas import DEFAULT_SCENE, normalize_scene

APP_VERSION = "7.0"
PROJECT_URL = "https://github.com/shpghc123-maker/TapsyncSHP"
# The donation links live on the project page, so they can change without a new exe.
SUPPORT_URL = PROJECT_URL + "#support-the-project"



# "center" / "vcenter": horizontal / vertical line through the middle of the picture (strips only)
# "col1".."col12": vertical columns across the picture, for a strip zigzagging up and down a wall
BORDER_EDGES = ("bottom", "top", "left", "right", "center", "vcenter")
EDGES = BORDER_EDGES + COLUMN_EDGES
TRANSITION_MAX_MS = 6000     # longest strip fade (tuning transition_ms)

DEVICE_TYPES = ["L920", "L930", "L530", "L535", "L630", "Generic"]
ZONE_DEVICE_TYPES = {"L920", "L930"}
STRIP_SEGMENTS = {"L920": 50, "L930": 50}  # Total addressable segments per model


def _runtime_path(filename):
    """Resolve a file path next to the executable (or script during dev)."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, filename)


CONFIG_FILE = _runtime_path("tapo_devices.json")
LOG_FILE = _runtime_path("tapsyncshp.log")
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 2  # tapsyncshp.log + .1 + .2 -> at most 3 files of 1 MB

log = logging.getLogger("tapsyncshp")


def load_env_file(override=True):
    """Load the saved credentials into the environment, exactly as written (a password
    may contain "${...}", which dotenv would otherwise expand)."""
    load_dotenv(_runtime_path(".env"), override=override, interpolate=False)


# Initial load of .env if present
load_env_file(override=False)


# -----------------------------
# Logging
# -----------------------------

def debug_env_enabled():
    return os.getenv("TAPSYNCSHP_DEBUG", "").strip() == "1"


def setup_logging():
    """Configure the "tapsyncshp" logger: INFO by default, DEBUG with TAPSYNCSHP_DEBUG=1.

    A frozen build without a console (windowed exe) writes to a rotating
    tapsyncshp.log next to the executable instead of stdout.
    """
    log.setLevel(logging.DEBUG if debug_env_enabled() else logging.INFO)
    if log.handlers:
        return
    log.propagate = False
    no_console = getattr(sys, "frozen", False) and (sys.stdout is None or sys.stderr is None)
    if no_console:
        try:
            handler = logging.handlers.RotatingFileHandler(
                LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
            )
        except OSError:
            handler = logging.NullHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s"))

        # Tracebacks would otherwise vanish without a console
        def excepthook(exc_type, exc, tb):
            log.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

        def thread_excepthook(args):
            name = args.thread.name if args.thread is not None else "?"
            log.critical("Uncaught exception in thread %s", name,
                         exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

        sys.excepthook = excepthook
        threading.excepthook = thread_excepthook
    else:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(handler)


# -----------------------------
# Helpers: credentials & config
# -----------------------------

GAMMA_MIN, GAMMA_MAX = 0.5, 3.0
# "Respuesta" (send policy of the screen modes, see ResponseProfile)
RESPONSE_FAST, RESPONSE_BALANCED, RESPONSE_SMOOTH = "fast", "balanced", "smooth"
RESPONSES = (RESPONSE_FAST, RESPONSE_BALANCED, RESPONSE_SMOOTH)
DEFAULT_RESPONSE = RESPONSE_BALANCED


def normalize_response(value):
    value = str(value).strip().lower() if value is not None else ""
    return value if value in RESPONSES else DEFAULT_RESPONSE

# "Al detener": what Stop / Quit does with the lights
ON_STOP_OFF, ON_STOP_RESTORE = "off", "restore"
ON_STOP_CHOICES = (ON_STOP_OFF, ON_STOP_RESTORE)


def normalize_on_stop(value):
    value = str(value).strip().lower() if value is not None else ""
    return value if value in ON_STOP_CHOICES else ON_STOP_OFF


TRAIL_MAX_S, SPREAD_MAX = 3.0, 2.0
COLUMN_BLEND_MAX, COLUMN_OVERLAP_MAX = 0.45, 0.5
SOFT_MAX_S, SOFT_BLUR_MAX = 10.0, 10.0

DEFAULT_TUNING = {
    "hue_eps": 4.0,
    "sv_eps": 3.0,
    "keepalive_s": 2.0,
    "win_timer_1ms": True,
    "boost_priority": True,
    "smoothing": "medium",  # "off" | "low" | "medium" | "high"
    "mode": DEFAULT_MODE,   # "video" | "soft"
    "soft_s": 0.8,          # soft mode: time constant (s) of each of its two filters
    "soft_blur": 1.5,       # soft mode: mixing between neighbouring segments (segments; 0 = off)
    "music_effect": DEFAULT_EFFECT,    # music mode: one of music.EFFECT_KEYS
    "xmas_scene": DEFAULT_SCENE,       # Christmas mode: one of xmas.SCENE_KEYS
    "music_palette": DEFAULT_PALETTE,  # music mode: one of music.PALETTE_KEYS
    "music_lead": 0.8,      # music mode: beats are drawn this share of the send time early (0 = off)
    "min_brightness": 0.0,  # screen modes: lowest LED brightness of a lit segment (0-60 %, 0 = off)
    "max_brightness": 100.0,  # every mode: highest LED brightness (10-100 %, 100 = no limit)
    "dark_boost": 0.0,      # screen modes: lift of dark scenes (0-100, 0 = off)
    "on_stop": ON_STOP_OFF,   # "off" | "restore": switch the lights off, or leave them as they were
    "natural_whites": True,   # screen modes, bulbs: near-gray colors with the white LEDs
    "gamma": 1.4,           # strip brightness curve: 1.0 = linear, higher = darker shadows
    "fixed_effect_id": True,  # reuse one effect id per strip, so frames update it in place
    "trail_s": 0.5,         # strips: a segment left by a moving object fades out over this time (0 = off)
    "spread": 1.0,          # strips: how much bright segments spill onto dark neighbours (0 = off)
    # The same filters for the 12 vertical columns (col1..col12), which hold only 4-5 segments each
    "column_blend": COLUMN_BLEND,      # spatial blend (side weight of a [a, 1-2a, a] kernel; 0 = off)
    "column_overlap": COLUMN_OVERLAP,  # window overlap between neighbouring segments (0-0.5)
    "column_spread": COLUMN_SPREAD,    # spill onto dark neighbours (0 = off, 1 = like the borders)
    "column_trail_s": COLUMN_TRAIL_S,  # trail cap (s): columns use min(trail_s, this)
    "hold_flashes": True,   # "Retener destellos": what flashes between two sends is still sent
    "color_weighting": DEFAULT_COLOR_WEIGHTING,  # "natural" | "vivid" ("Colores: Natural / Vivos")
    "response": DEFAULT_RESPONSE,  # "fast" | "balanced" | "smooth" ("Respuesta"; smooth = as before 5.7)
    # Experimental: strips fade between frames by themselves. Slower (~300 vs ~244 ms per frame
    # on an L930) and it did not make motion look smoother.
    "hw_transition": False,
    "transition_ms": 350.0,  # length of that fade (scene cuts use 0)
}

# Defaults for every top-level key of tapo_devices.json (missing keys fall back to these)
DEFAULT_CONFIG = {
    "monitor": 0,
    "devices": [],
    "show_stats": not getattr(sys, "frozen", False),  # visible as a script, hidden in the exe
    "letterbox": letterbox.normalize_config(None),     # mode "auto"
    "capture": capture.DEFAULT_CAPTURE,
    "tuning": DEFAULT_TUNING,
}


# Held during every read and every read-change-write: the GUI and the sync thread both save
_config_lock = threading.RLock()
BACKUP_SUFFIX = ".bak"     # copy of the last saved config, used if the file gets damaged
REPLACE_TRIES = 5          # Windows refuses to replace a file that an antivirus or indexer
REPLACE_WAIT_S = 0.05      # has open at that moment


def _load_json(path):
    """Config dict stored in ``path``; raises OSError / ValueError if there is none."""
    with open(path, "r") as f:
        data = json.load(f)
    if isinstance(data, list):
        return {"devices": data}    # original format: a flat list of devices
    if not isinstance(data, dict):
        raise ValueError("not a TapsyncSHP config")  # noqa: TRY004 - handled like invalid JSON
    return data


def _read_config():
    """Raw config dict ({} if missing). If it is damaged, its backup copy is used instead.

    The original format (a flat list of devices) is returned as {"devices": [...]}.
    """
    with _config_lock:
        try:
            return _load_json(CONFIG_FILE)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("Could not read %s: %s", CONFIG_FILE, e)
        try:
            data = _load_json(CONFIG_FILE + BACKUP_SUFFIX)
        except (OSError, ValueError):
            return {}
        log.warning("Using the backup copy %s", CONFIG_FILE + BACKUP_SUFFIX)
        return data


def _replace_file(path, text):
    """Write ``path`` in one step: it always holds the old or the new text, never a part.
    Only if another program keeps it open (Windows) is it overwritten in place instead."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(1, REPLACE_TRIES + 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt < REPLACE_TRIES:
                time.sleep(REPLACE_WAIT_S)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.remove(tmp)


def _write_config(data):
    text = json.dumps(data, indent=4)   # before touching the files: it may fail
    with _config_lock:
        try:
            # First, so it is complete if writing the config itself is interrupted
            _replace_file(CONFIG_FILE + BACKUP_SUFFIX, text)
        except OSError as e:
            log.warning("Could not save the backup copy of %s: %s", CONFIG_FILE, e)
        _replace_file(CONFIG_FILE, text)


def _clean_devices(raw):
    cleaned = []
    if not isinstance(raw, list):
        return cleaned
    for d in raw:
        if not isinstance(d, dict):
            continue
        ip = str(d.get("ip", "") or "")
        typ = d.get("type", "Generic")
        if typ not in DEVICE_TYPES:
            typ = "Generic"
        mappings = d.get("mappings", [])
        if not isinstance(mappings, list):
            mappings = []
        if not mappings and typ in ZONE_DEVICE_TYPES:
            # Backward compat: convert old zones/position format
            position = d.get("position", "bottom")
            if position not in ("top", "bottom", "left", "right"):
                position = "bottom"
            total = STRIP_SEGMENTS.get(typ, 50)
            mappings = [{"start": 0, "end": total - 1, "edge": position}]
        edge = d.get("edge", "all")
        if edge not in ("all", "bottom", "top", "left", "right"):
            edge = "all"
        entry = {"ip": ip, "type": typ, "mappings": mappings, "edge": edge}
        mac = discovery.normalize_mac(d.get("mac"))
        if mac:
            entry["mac"] = mac  # follows the device when its IP changes
        cleaned.append(entry)
    return cleaned


def _update_devices(change):
    """Apply ``change(device dict) -> bool`` to every saved device; saves (and returns True)
    if any of them changed."""
    with _config_lock:
        data = _read_config()
        devices = data.get("devices")
        if not isinstance(devices, list):
            return False
        changed = [change(d) for d in devices if isinstance(d, dict)]
        if any(changed):
            _write_config(data)
        return any(changed)


def update_device_address(mac, ip):
    """Persist a device's new IP (found by its MAC); returns True if the config changed."""
    mac = discovery.normalize_mac(mac)

    def change(d):
        if discovery.normalize_mac(d.get("mac")) != mac or d.get("ip") == ip:
            return False
        d["ip"] = ip
        return True

    return bool(mac) and _update_devices(change)


def remember_device_mac(ip, mac):
    """Store the MAC of the configured device at `ip` (learned by discovery); True if it changed."""
    mac = discovery.normalize_mac(mac)

    def change(d):
        if d.get("ip") != ip or discovery.normalize_mac(d.get("mac")) == mac:
            return False
        d["mac"] = mac
        return True

    return bool(mac) and _update_devices(change)


def load_config():
    """Return (devices, monitor_index); accepts the original flat-list format too."""
    data = _read_config()
    try:
        monitor_index = max(0, int(data.get("monitor", DEFAULT_CONFIG["monitor"])))
    except (TypeError, ValueError):
        monitor_index = DEFAULT_CONFIG["monitor"]
    return _clean_devices(data.get("devices", DEFAULT_CONFIG["devices"])), monitor_index


def load_show_stats():
    """Read the "show_stats" flag, falling back to the default."""
    data = _read_config()
    if "show_stats" in data:
        return bool(data["show_stats"])
    return DEFAULT_CONFIG["show_stats"]


def _read_tuning_raw():
    tuning = _read_config().get("tuning")
    return tuning if isinstance(tuning, dict) else None


def load_tuning():
    """Read optional send-filter tuning ("tuning" key), falling back to defaults per field."""
    defaults = DEFAULT_CONFIG["tuning"]
    tuning = dict(defaults)
    raw = _read_tuning_raw() or {}
    for key, default in defaults.items():
        if key == "smoothing":
            tuning[key] = normalize_smoothing(raw.get(key, default))
            continue
        if key == "mode":
            tuning[key] = normalize_mode(raw.get(key, default))
            continue
        if key == "xmas_scene":
            tuning[key] = normalize_scene(raw.get(key, default))
            continue
        if key == "music_effect":
            tuning[key] = normalize_effect(raw.get(key, default))
            continue
        if key == "music_palette":
            tuning[key] = normalize_palette(raw.get(key, default))
            continue
        if key == "color_weighting":
            tuning[key] = normalize_color_weighting(raw.get(key, default))
            continue
        if key == "response":
            tuning[key] = normalize_response(raw.get(key, default))
            continue
        if key == "on_stop":
            tuning[key] = normalize_on_stop(raw.get(key, default))
            continue
        if isinstance(default, bool):
            value = raw.get(key, default)
            if isinstance(value, bool):
                tuning[key] = value
            continue
        try:
            value = float(raw.get(key, default))
            if value >= 0:
                tuning[key] = value
        except (TypeError, ValueError):
            pass
    # json also accepts NaN/Infinity; NaN fails every comparison
    tuning["gamma"] = min(max(tuning["gamma"], GAMMA_MIN), GAMMA_MAX)
    tuning["transition_ms"] = min(tuning["transition_ms"], float(TRANSITION_MAX_MS))
    tuning["trail_s"] = min(tuning["trail_s"], TRAIL_MAX_S)
    tuning["spread"] = min(tuning["spread"], SPREAD_MAX)
    tuning["column_blend"] = min(tuning["column_blend"], COLUMN_BLEND_MAX)
    tuning["column_overlap"] = min(tuning["column_overlap"], COLUMN_OVERLAP_MAX)
    tuning["column_spread"] = min(tuning["column_spread"], SPREAD_MAX)
    tuning["column_trail_s"] = min(tuning["column_trail_s"], TRAIL_MAX_S)
    tuning["soft_s"] = min(tuning["soft_s"], SOFT_MAX_S)
    tuning["soft_blur"] = min(tuning["soft_blur"], SOFT_BLUR_MAX)
    tuning["music_lead"] = min(tuning["music_lead"], 1.5)
    tuning["min_brightness"] = min(tuning["min_brightness"], float(MIN_BRIGHTNESS_MAX))
    tuning["max_brightness"] = min(max(tuning["max_brightness"], float(MAX_BRIGHTNESS_MIN)), 100.0)
    tuning["dark_boost"] = min(tuning["dark_boost"], float(DARK_BOOST_MAX))
    return tuning


def load_letterbox():
    """Read the "letterbox" black-bar config (default mode "auto")."""
    return letterbox.normalize_config(_read_config().get("letterbox", DEFAULT_CONFIG["letterbox"]))


def load_capture():
    """Read the "capture" backend preference ("auto" | "dxgi" | "gdi"), default "auto"."""
    return capture.normalize_capture(_read_config().get("capture", DEFAULT_CONFIG["capture"]))


def save_config(devices, monitor_index=0, show_stats=None, letterbox_cfg=None, capture_mode=None):
    """Write devices/monitor (and optionally the UI options); other saved keys such as "tuning" are kept."""
    with _config_lock:
        data = _read_config()
        if show_stats is None:
            show_stats = load_show_stats()
        if letterbox_cfg is None:
            letterbox_cfg = load_letterbox()
        if capture_mode is None:
            capture_mode = load_capture()
        data.update({
            "monitor": monitor_index,
            "devices": devices,
            "show_stats": bool(show_stats),
            "letterbox": letterbox.normalize_config(letterbox_cfg),
            "capture": capture.normalize_capture(capture_mode),
        })
        _write_config(data)


def _update_config_key(key, value):
    """Persist a single top-level key, keeping the rest of the config intact."""
    with _config_lock:
        data = _read_config()
        data.setdefault("monitor", DEFAULT_CONFIG["monitor"])
        data.setdefault("devices", [])
        data[key] = value
        _write_config(data)


def save_show_stats(show_stats):
    """Persist only the "show_stats" flag, keeping the rest of the config intact."""
    _update_config_key("show_stats", bool(show_stats))


def save_letterbox(letterbox_cfg):
    """Persist only the "letterbox" config, keeping the rest of the config intact."""
    _update_config_key("letterbox", letterbox.normalize_config(letterbox_cfg))


def save_capture(capture_mode):
    """Persist only the "capture" backend preference, keeping the rest of the config intact."""
    _update_config_key("capture", capture.normalize_capture(capture_mode))


def save_smoothing(level):
    """Persist only tuning["smoothing"], keeping the other tuning fields and config intact."""
    save_tuning_key("smoothing", normalize_smoothing(level))


def save_tuning_key(key, value):
    """Persist one tuning field, keeping the other tuning fields and config intact."""
    with _config_lock:
        tuning = dict(_read_tuning_raw() or {})
        tuning[key] = value
        _update_config_key("tuning", tuning)


def save_mode(mode):
    """Persist only tuning["mode"], keeping the other tuning fields and config intact."""
    save_tuning_key("mode", normalize_mode(mode))


def _clean_mappings(raw, total):
    """Keep only well-formed mapping entries that fit a strip of `total` segments."""
    cleaned = []
    if not isinstance(raw, list):
        return cleaned
    for m in raw:
        if not isinstance(m, dict) or m.get("edge") not in EDGES:
            continue
        try:
            start, end = int(m.get("start", 0)), int(m.get("end", 0))
        except (TypeError, ValueError):
            continue
        start, end = max(0, start), min(total - 1, end)
        if start > end:
            continue
        entry = {"start": start, "end": end, "edge": m["edge"]}
        if m.get("reverse"):
            entry["reverse"] = True
        cleaned.append(entry)
    return cleaned


def load_zone_profiles():
    """Saved zone-mapping profiles: {name: {"type": str, "mappings": [...]}}."""
    raw = _read_config().get("zone_profiles")
    profiles = {}
    if not isinstance(raw, dict):
        return profiles
    for name, prof in raw.items():
        if isinstance(name, str) and name.strip() and isinstance(prof, dict):
            mappings = prof.get("mappings")
            if isinstance(mappings, list):
                profiles[name] = {"type": str(prof.get("type", "")), "mappings": mappings}
    return profiles


def save_zone_profiles(profiles):
    """Persist only the "zone_profiles" dict, keeping the rest of the config intact."""
    _update_config_key("zone_profiles", profiles)


def get_credentials():
    """Return (email, password) from current environment."""
    email = os.getenv("TAPO_USERNAME") or ""
    password = os.getenv("TAPO_PASSWORD") or ""
    return email, password


def _env_quote(value):
    """Value for a .env line that is read back unchanged, whatever it contains."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def write_env_file(email, password):
    """Write .env file and update environment variables."""
    content = f"TAPO_USERNAME={_env_quote(email)}\nTAPO_PASSWORD={_env_quote(password)}\n"
    with open(_runtime_path(".env"), "w", encoding="utf-8") as f:
        f.write(content)

    # Reload into process environment
    os.environ["TAPO_USERNAME"] = email
    os.environ["TAPO_PASSWORD"] = password
    load_env_file()


def credentials_exist():
    email, password = get_credentials()
    return bool(email and password)
