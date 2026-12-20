"""
TapoSync
Screen-reactive lighting for Tapo smart bulbs & light strips.

TapoSync turns your existing Tapo devices into ambient lighting that follows
your screen in real time. Point it at your monitor once, save your devices,
and forget it – TapoSync runs quietly from the tray.

Highlights:
- Free and open source
- Simple PyQt6 GUI with system tray icon
- Add/remove Tapo devices with model selection
- Credentials dialog that creates/updates .env for non-technical users
- Soft glassy UI styled for Windows 11
- User-friendly error messages for credentials, IP issues, and device control
"""

import asyncio
import collections
import ctypes
import dataclasses
import json
import logging
import logging.handlers
import os
import statistics
import sys
import threading
import time

import mss
import numpy as np
from dotenv import load_dotenv
from PyQt6.QtCore import QObject, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QActionGroup, QBrush, QColor, QIcon, QPainter, QPalette, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)
from tapo import ApiClient
from tapo.requests import (
    LightingEffect,
    LightingEffectType,
    SegmentEffect,
    SegmentEffectType,
)

import capture
import discovery
import letterbox
from audio import AudioEngine
from color import (
    COLOR_VIVID,
    COLOR_WEIGHTINGS,
    COLUMN_BLEND,
    COLUMN_COUNT,
    COLUMN_EDGES,
    COLUMN_OVERLAP,
    COLUMN_SPREAD,
    COLUMN_TRAIL_S,
    DARK_BOOST_MAX,
    DEFAULT_COLOR_WEIGHTING,
    DEFAULT_MODE,
    FLASH_WINDOW_S,
    MIN_BRIGHTNESS_MAX,
    MODE_MUSIC,
    MODE_SOFT,
    MODE_VIDEO,
    MODE_XMAS,
    MODES,
    OFF_STATE,
    SMOOTHING_LEVELS,
    SMOOTHING_TAU,
    SPREAD_TAPS,
    AdaptiveSmoother,
    DevicePlan,
    JumpTracker,
    SamplingPlan,
    SoftSmoother,
    apply_gamma,
    blur_matrix,
    boost_dark,
    device_rows,
    downsample_area,
    lift_floor,
    normalize_color_weighting,
    normalize_mode,
    normalize_smoothing,
    pick_flashes,
    reduction_factor,
    same_scene,
)
from music import (
    DEFAULT_EFFECT,
    DEFAULT_PALETTE,
    EFFECT_KEYS,
    EFFECTS,
    PALETTE_KEYS,
    PALETTES,
    MusicVisualizer,
    normalize_effect,
    normalize_palette,
)
from xmas import DEFAULT_SCENE, SCENE_KEYS, SCENES, ChristmasLights, normalize_scene

# Newer tapo releases renamed SegmentEffectType.None to NONE
APP_VERSION = "5.7"

SEGMENT_EFFECT_NONE = getattr(SegmentEffectType, "None", None) or SegmentEffectType.NONE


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
LOG_FILE = _runtime_path("taposync.log")
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 2  # taposync.log + .1 + .2 -> at most 3 files of 1 MB

log = logging.getLogger("taposync")

# Initial load of .env if present
load_dotenv(_runtime_path(".env"))


# -----------------------------
# Logging
# -----------------------------

def debug_env_enabled():
    return os.getenv("TAPOSYNC_DEBUG", "").strip() == "1"


def setup_logging():
    """Configure the "taposync" logger: INFO by default, DEBUG with TAPOSYNC_DEBUG=1.

    A frozen build without a console (windowed exe) writes to a rotating
    taposync.log next to the executable instead of stdout.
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
    "dark_boost": 0.0,      # screen modes: lift of dark scenes (0-100, 0 = off)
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


def _read_config():
    """Raw config dict ({} if missing or unreadable).

    The original format (a flat list of devices) is returned as {"devices": [...]}.
    """
    try:
        with open(CONFIG_FILE, "r") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("Could not read %s: %s", CONFIG_FILE, e)
        return {}
    if isinstance(data, list):
        return {"devices": data}
    return data if isinstance(data, dict) else {}


def _write_config(data):
    with open(CONFIG_FILE, "w") as f:
        json.dump(data, f, indent=4)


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


def update_device_address(mac, ip):
    """Persist a device's new IP (found by its MAC); returns True if the config changed."""
    mac = discovery.normalize_mac(mac)
    data = _read_config()
    devices = data.get("devices")
    if not mac or not isinstance(devices, list):
        return False
    changed = False
    for d in devices:
        if isinstance(d, dict) and discovery.normalize_mac(d.get("mac")) == mac and d.get("ip") != ip:
            d["ip"] = ip
            changed = True
    if changed:
        _write_config(data)
    return changed


def remember_device_mac(ip, mac):
    """Store the MAC of the configured device at `ip` (learned by discovery); True if it changed."""
    mac = discovery.normalize_mac(mac)
    data = _read_config()
    devices = data.get("devices")
    if not mac or not isinstance(devices, list):
        return False
    changed = False
    for d in devices:
        if isinstance(d, dict) and d.get("ip") == ip and discovery.normalize_mac(d.get("mac")) != mac:
            d["mac"] = mac
            changed = True
    if changed:
        _write_config(data)
    return changed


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
    tuning = dict(_read_tuning_raw() or {})
    tuning["smoothing"] = normalize_smoothing(level)
    _update_config_key("tuning", tuning)


def save_tuning_key(key, value):
    """Persist one tuning field, keeping the other tuning fields and config intact."""
    tuning = dict(_read_tuning_raw() or {})
    tuning[key] = value
    _update_config_key("tuning", tuning)


def save_mode(mode):
    """Persist only tuning["mode"], keeping the other tuning fields and config intact."""
    tuning = dict(_read_tuning_raw() or {})
    tuning["mode"] = normalize_mode(mode)
    _update_config_key("tuning", tuning)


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


# -----------------------------
# Windows jitter tweaks (timer resolution + process priority)
# -----------------------------

NORMAL_PRIORITY_CLASS = 0x20
ABOVE_NORMAL_PRIORITY_CLASS = 0x8000
THREAD_PRIORITY_ABOVE_NORMAL = 1


def _win_api():
    """Private WinDLL handles with explicit prototypes (keeps global ctypes.windll untouched)."""
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32")
    winmm = ctypes.WinDLL("winmm")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentThread.restype = wintypes.HANDLE
    kernel32.GetCurrentThread.argtypes = []
    kernel32.SetPriorityClass.restype = wintypes.BOOL
    kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.SetThreadPriority.restype = wintypes.BOOL
    kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    winmm.timeBeginPeriod.restype = wintypes.UINT
    winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
    winmm.timeEndPeriod.restype = wintypes.UINT
    winmm.timeEndPeriod.argtypes = [wintypes.UINT]
    return kernel32, winmm


class WindowsTweaks:
    """1 ms timer resolution + ABOVE_NORMAL priority while syncing; no-op outside Windows.

    Process-wide state is reference counted so overlapping runs stay balanced.
    """

    _lock = threading.Lock()
    _timer_refs = 0
    _priority_refs = 0
    _api = None

    def __init__(self, win_timer_1ms=True, boost_priority=True):
        self.win_timer_1ms = bool(win_timer_1ms)
        self.boost_priority = bool(boost_priority)
        self._timer_on = False
        self._priority_on = False

    @classmethod
    def from_tuning(cls, tuning):
        return cls(tuning.get("win_timer_1ms", True), tuning.get("boost_priority", True))

    @classmethod
    def _get_api(cls):
        if cls._api is None:
            cls._api = _win_api()
        return cls._api

    def apply(self):
        if sys.platform != "win32" or self._timer_on or self._priority_on:
            return
        if not (self.win_timer_1ms or self.boost_priority):
            return
        with WindowsTweaks._lock:
            try:
                kernel32, winmm = self._get_api()
            except (OSError, AttributeError):
                return
            if self.win_timer_1ms:
                try:
                    if winmm.timeBeginPeriod(1) == 0:  # TIMERR_NOERROR
                        self._timer_on = True
                        WindowsTweaks._timer_refs += 1
                except OSError:
                    pass
            if self.boost_priority:
                try:
                    if WindowsTweaks._priority_refs > 0 or kernel32.SetPriorityClass(
                        kernel32.GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS
                    ):
                        self._priority_on = True
                        WindowsTweaks._priority_refs += 1
                except OSError:
                    pass
        timer = "1ms" if self._timer_on else "default"
        prio = "above_normal" if self._priority_on else "normal"
        log.debug("[tweaks] timer=%s priority=%s", timer, prio)

    def restore(self):
        if sys.platform != "win32" or not (self._timer_on or self._priority_on):
            return
        with WindowsTweaks._lock:
            kernel32, winmm = self._get_api()
            if self._timer_on:
                self._timer_on = False
                WindowsTweaks._timer_refs -= 1
                try:
                    winmm.timeEndPeriod(1)
                except OSError:
                    pass
            if self._priority_on:
                self._priority_on = False
                WindowsTweaks._priority_refs -= 1
                if WindowsTweaks._priority_refs == 0:
                    try:
                        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), NORMAL_PRIORITY_CLASS)
                    except OSError:
                        pass
        log.debug("[tweaks] restored")

    @classmethod
    def boost_current_thread(cls):
        """Raise the calling thread to THREAD_PRIORITY_ABOVE_NORMAL (dies with the thread)."""
        if sys.platform != "win32":
            return
        try:
            kernel32, _ = cls._get_api()
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), THREAD_PRIORITY_ABOVE_NORMAL)
        except (OSError, AttributeError):
            pass


# -----------------------------
# Loop timing statistics
# -----------------------------

def _p50_p95(samples):
    """Return (p50, p95) of a list of samples."""
    if not samples:
        return 0.0, 0.0
    if len(samples) == 1:
        return samples[0], samples[0]
    q = statistics.quantiles(samples, n=20, method="inclusive")
    return q[9], q[18]


class LoopStats:
    """Thread-safe timing accumulator, reported about once per second.

    Capture/compute samples come from the producer thread; send/age samples
    come from the per-device asyncio tasks.
    """

    def __init__(self, interval=1.0):
        self.interval = interval
        self._lock = threading.Lock()
        self.backend = "-"  # capture backend in use (persists across reports)
        self._urgent_wait = None  # ms, last urgent send (persists across reports)
        self._reset(time.perf_counter())

    def _reset(self, now):
        self.capture_ms = []
        self.compute_ms = []
        self.loop_ms = []
        self.send_ms = {}
        self.age_ms = []
        self.frames = 0
        self.idle_frames = 0
        self.dropped = 0
        self.errors = 0
        self.skipped = 0
        self._last_report = now

    def set_backend(self, name):
        with self._lock:
            self.backend = name

    def add_idle(self):
        """Producer: the capture backend reported no new frame (static screen)."""
        with self._lock:
            self.idle_frames += 1

    def add_frame(self, capture_ms, compute_ms, loop_ms, dropped_prev=False):
        """Producer: one captured+computed frame was published."""
        with self._lock:
            self.capture_ms.append(capture_ms)
            self.compute_ms.append(compute_ms)
            self.loop_ms.append(loop_ms)
            self.frames += 1
            if dropped_prev:
                self.dropped += 1

    def add_send(self, ip, ms, age_ms=None, error=False):
        """Device task: one request finished (successfully or not)."""
        with self._lock:
            self.send_ms.setdefault(ip, []).append(ms)
            if age_ms is not None:
                self.age_ms.append(age_ms)
            if error:
                self.errors += 1

    def add_urgent_wait(self, ms):
        """Device task: an urgent change (cut, jump, flash) waited this long before its send."""
        with self._lock:
            self._urgent_wait = ms

    def add_skip(self):
        """Device task: a frame was not sent because nothing changed noticeably."""
        with self._lock:
            self.skipped += 1

    def maybe_report(self, now=None):
        """Return a one-line summary and reset if the interval elapsed, else None."""
        if now is None:
            now = time.perf_counter()
        with self._lock:
            elapsed = now - self._last_report
            if elapsed < self.interval:
                return None

            def fmt(samples, decimals=0):
                p50, p95 = _p50_p95(samples)
                return f"{p50:.{decimals}f}/{p95:.{decimals}f}ms"

            fps = self.frames / elapsed if elapsed > 0 else 0.0
            drop_rate = (self.dropped / self.frames * 100.0) if self.frames else 0.0
            parts = [
                f"[stats] src={self.backend}",
                f"fps={fps:.1f}",
                f"cap p50/p95={fmt(self.capture_ms)}",
                f"comp={fmt(self.compute_ms, 1)}",
            ]
            for ip, samples in self.send_ms.items():
                hz = len(samples) / elapsed if elapsed > 0 else 0.0
                # One request in flight per device: the summed send time is the channel's busy time
                busy = min(100.0, sum(samples) / (elapsed * 10.0)) if elapsed > 0 else 0.0
                parts.append(f"send {ip}={fmt(samples)}@{hz:.1f}Hz busy={busy:.0f}%")
            if self._urgent_wait is not None:
                parts.append(f"urgent_wait={self._urgent_wait:.0f}ms")
            parts.append(f"age={fmt(self.age_ms)}")
            parts.append(f"loop={fmt(self.loop_ms)}")
            parts.append(f"drop={drop_rate:.0f}%")
            skip_rate = self.skipped / elapsed if elapsed > 0 else 0.0
            parts.append(f"skip={skip_rate:.0f}")
            parts.append(f"idle_frames={self.idle_frames}")
            if self.errors:
                parts.append(f"err={self.errors}")
            line = " ".join(parts)
            self._reset(now)
            return line


# -----------------------------
# Frame capture loop settings (color math lives in color.py)
# -----------------------------

MAX_CAPTURE_FPS = 60
DXGI_RETRY_SECONDS = 5.0       # after falling back to GDI mid-run, retry DXGI (doubling) ...
DXGI_RETRY_MAX_SECONDS = 60.0  # ... up to this interval
ALL_DEVICES_LOST_S = 20.0    # every device without a successful send this long -> stop and warn
DEVICE_LOST_S = 20.0         # one device without a successful send this long -> non-blocking notice
DEVICE_RETRY_S = 2.0         # retry interval for a device that keeps failing
DISCOVERY_TIMEOUT_S = 3      # LAN broadcast to find devices whose IP changed (by MAC)
DISCOVERY_MIN_GAP_S = 20.0   # a failing device searches the network at most this often
DEVICE_CONNECT_TIMEOUT_S = 10.0  # cap for one reconnect attempt (tapo's own default is 30 s)
DEVICE_OFF_TIMEOUT_S = 3.0   # cap for turning one device off on Stop
STOP_JOIN_TIMEOUT_S = 2.0    # max time stop(join=True) blocks the GUI thread
PREVIOUS_RUN_WAIT_S = 15.0   # a new run waits (off the GUI thread) for the previous one to finish
LOW_V_HUE_IGNORE = 8   # below this (LED) brightness a hue change is imperceptible
RAMP_POLL_S = 0.03     # with no new frames, pace of the steps that finish a fade
IDLE_PAUSE_S = 0.002   # breather after a DXGI wait that brought no new image
DXGI_WAIT_MS = 50      # max time the capture thread blocks waiting for a new desktop frame
TRANSITION_MAX_MS = 6000
HW_TAU_SCALE = 0.5     # software smoothing left when the strip fades by itself (avoids adding lags)
EFFECT_ID_PREFIX = "7a906f5fc0d84e2b9d31"   # + device index -> 32 hex chars


async def connect_device(client, typ, ip):
    """Open the tapo handler for one configured device and switch it on."""
    factories = {
        "L920": "l920",
        "L930": "l930",
        "L530": "l530",
        "L535": "l535",
        "L630": "l630",
    }
    # tapo >= 0.9 removed ApiClient.generic(); a color-bulb handler covers what "Generic" needs
    factory = factories.get(typ) or ("generic" if hasattr(client, "generic") else "l530")
    dev = await getattr(client, factory)(ip)
    await dev.on()
    return dev


async def discover_devices(timeout_s=DISCOVERY_TIMEOUT_S):
    """Tapo devices on the LAN (module-level so tests can replace it)."""
    return await discovery.discover(timeout_s)


def error_text(err):
    """Readable error for logs (timeouts have an empty str())."""
    return str(err) or type(err).__name__


def is_session_error(err):
    """True for errors that only need refresh_session() instead of a full reconnect."""
    text = str(err)
    return "SessionTimeout" in text or "403" in text


async def turn_off_devices(devices):
    """Switch every device off concurrently; failures/timeouts of one don't affect the others."""
    async def off(entry):
        try:
            await asyncio.wait_for(entry["dev"].off(), DEVICE_OFF_TIMEOUT_S)
        except Exception as e:
            log.warning("Could not turn off %s: %s", entry["ip"], error_text(e))

    await asyncio.gather(*(off(entry) for entry in devices))


RAMP_HUE_EPS = 1.0   # skip thresholds while the smoother is ramping (deg / %)
RAMP_SV_EPS = 1.0


def payload_changed(prev, new, hue_eps, sv_eps):
    """True if new differs noticeably from prev (both (values Nx3, off mask N)).

    The brightness threshold shrinks with brightness (10 % of it, at least 1): a 3-point
    step is invisible at 80 % but very visible at 5 %.
    """
    if prev is None or new is None:
        return True
    prev_vals, prev_off = prev
    new_vals, new_off = new
    if prev_vals.shape != new_vals.shape or np.any(prev_off != new_off):
        return True
    on = ~new_off
    if not np.any(on):
        return False
    a = prev_vals[on]
    b = new_vals[on]
    dh = np.abs(a[:, 0] - b[:, 0]) % 360.0
    dh = np.minimum(dh, 360.0 - dh)
    dh[np.maximum(a[:, 2], b[:, 2]) < LOW_V_HUE_IGNORE] = 0.0
    ds = np.abs(a[:, 1] - b[:, 1])
    ds[np.maximum(a[:, 2], b[:, 2]) < LOW_V_HUE_IGNORE] = 0.0
    dv = np.abs(a[:, 2] - b[:, 2])
    v_eps = np.minimum(sv_eps, np.maximum(1.0, 0.1 * np.maximum(a[:, 2], b[:, 2])))
    return bool(dh.max() >= hue_eps or ds.max() >= sv_eps or np.any(dv >= v_eps))


# "Respuesta": an L930 takes one write at a time (~0.4 s each). Sending every small step of a
# slow scene keeps it busy nearly all the time, so a scene cut waits for the write in flight.
# Outside "Suave", only urgent changes go out at once; gradual ones wait until they add up.
URGENT_JUMP_ROWS = 3   # abrupt changes (JumpTracker) in this many rows at once = urgent
URGENT_SAT = 40        # a hue change is urgent only between colors at least this saturated


@dataclasses.dataclass(frozen=True)
class ResponseProfile:
    """Send policy of the screen modes (LED units: percent, degrees, seconds)."""
    urgent_v: float      # brightness change in some row that is sent at once
    urgent_h: float      # hue change (saturated rows) that is sent at once
    gradual_v: float     # otherwise: accumulated change needed to send ...
    gradual_h: float
    gradual_s: float
    max_s: float         # ... or this long since the last send (any change left is sent then)
    keepalive_s: float   # resend an unchanged picture at most this often


# "smooth" has no profile: every change is sent as before 5.7
RESPONSE_PROFILES = {
    RESPONSE_BALANCED: ResponseProfile(15.0, 25.0, 6.0, 10.0, 10.0, 2.0, 4.0),
    RESPONSE_FAST: ResponseProfile(15.0, 25.0, 10.0, 18.0, 15.0, 4.0, 6.0),
}


def change_size(prev, new):
    """Largest per-row change between two payloads ((values Nx3, off N) each), as
    (brightness, hue, saturation, hue between saturated colors). Off rows count as black."""
    prev_vals, prev_off = prev
    new_vals, new_off = new
    va = np.where(prev_off, 0.0, prev_vals[:, 2])
    vb = np.where(new_off, 0.0, new_vals[:, 2])
    dv = float(np.abs(va - vb).max()) if len(va) else 0.0
    lit = ~prev_off & ~new_off & (np.maximum(va, vb) >= LOW_V_HUE_IGNORE)
    if not np.any(lit):
        return dv, 0.0, 0.0, 0.0
    a, b = prev_vals[lit], new_vals[lit]
    dh = np.abs(a[:, 0] - b[:, 0]) % 360.0
    dh = np.minimum(dh, 360.0 - dh)
    ds = np.abs(a[:, 1] - b[:, 1])
    sat = np.minimum(a[:, 1], b[:, 1]) >= URGENT_SAT
    return dv, float(dh.max()), float(ds.max()), float(dh[sat].max()) if np.any(sat) else 0.0


def send_decision(profile, prev, new, eps, urgent=False, since_last_s=0.0):
    """(send, urgent) for a candidate payload. ``profile`` None = "Suave": exactly
    payload_changed. Otherwise urgent changes (``urgent`` from cuts / jumps / held
    flashes, or a big change in some row) are sent at once, gradual ones only once they
    reach the profile's thresholds or ``max_s`` has passed since the last send."""
    if profile is None or prev is None or prev[0].shape != new[0].shape:
        return payload_changed(prev, new, *eps), bool(urgent)
    dv, dh, ds, dh_sat = change_size(prev, new)
    if urgent or dv >= profile.urgent_v or dh_sat >= profile.urgent_h:
        return payload_changed(prev, new, *eps), True
    if dv >= profile.gradual_v or dh >= profile.gradual_h or ds >= profile.gradual_s:
        return True, False
    if since_last_s >= profile.max_s:
        # The rest of a fade: whatever is left, so it ends exactly on its final value
        return payload_changed(prev, new, RAMP_HUE_EPS, RAMP_SV_EPS), False
    return False, False


class LatestFrame:
    """Single-slot mailbox: newest frame wins, older unread frames are discarded.

    It also keeps the frames of the last ``history_s`` seconds (``recent_since``), so a
    consumer that was busy can still see what was shown meanwhile ("Retener destellos").
    """

    def __init__(self, history_s=0.0):
        self._cond = threading.Condition()
        self._version = 0
        self._data = None
        self._taken = True
        self._closed = False
        self._wakers = []   # (loop, asyncio.Event) of asyncio consumers
        self._history_s = float(history_s)
        self._history = collections.deque()   # (version, data, publish time)

    def subscribe(self, loop):
        """Return an asyncio.Event (owned by ``loop``) that is set on every publish/close."""
        event = asyncio.Event()
        with self._cond:
            self._wakers.append((loop, event))
        return event

    def _wake(self):
        for loop, event in self._wakers:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:    # loop already closed
                pass

    def publish(self, data):
        """Store data as the newest frame. Returns True if the previous one was never read."""
        with self._cond:
            dropped_prev = self._data is not None and not self._taken
            self._version += 1
            self._data = data
            if self._history_s > 0:
                now = time.perf_counter()
                self._history.append((self._version, data, now))
                while self._history and now - self._history[0][2] > self._history_s:
                    self._history.popleft()
            self._taken = False
            self._cond.notify_all()
            self._wake()
            return dropped_prev

    def recent_since(self, version):
        """[(version, data), ...] of the kept frames newer than ``version``, oldest first."""
        with self._cond:
            return [(v, d) for v, d, _ in self._history if v > version]

    def take_newer(self, seen_version):
        """Non-blocking wait_newer: (version, data), or (seen_version, None) if nothing newer."""
        with self._cond:
            if self._closed or self._version <= seen_version:
                return seen_version, None
            self._taken = True
            return self._version, self._data

    def wait_newer(self, seen_version, timeout):
        """Block until a version newer than seen_version exists (or timeout/close).

        Returns (version, data); on timeout or close returns (seen_version, None).
        """
        with self._cond:
            self._cond.wait_for(
                lambda: self._closed or self._version > seen_version, timeout
            )
            if self._closed or self._version <= seen_version:
                return seen_version, None
            self._taken = True
            return self._version, self._data

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            self._wake()


def get_credentials():
    """Return (email, password) from current environment."""
    email = os.getenv("TAPO_USERNAME") or ""
    password = os.getenv("TAPO_PASSWORD") or ""
    return email, password


def write_env_file(email, password):
    """Write .env file and update environment variables."""
    content = f"TAPO_USERNAME={email}\nTAPO_PASSWORD={password}\n"
    env_path = _runtime_path(".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write(content)

    # Reload into process environment
    os.environ["TAPO_USERNAME"] = email
    os.environ["TAPO_PASSWORD"] = password
    load_dotenv(env_path, override=True)


def credentials_exist():
    email, password = get_credentials()
    return bool(email and password)


# -----------------------------
# Credentials Dialog
# -----------------------------

class CredentialsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Tapo Credentials")
        self.setMinimumWidth(360)

        email, password = get_credentials()

        layout = QVBoxLayout()
        form = QFormLayout()

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("your-tapo-email@example.com")
        self.email_edit.setText(email)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Tapo password")
        if password:
            self.password_edit.setText(password)

        form.addRow("Tapo Email:", self.email_edit)
        form.addRow("Tapo Password:", self.password_edit)

        layout.addLayout(form)

        buttons = QHBoxLayout()
        save_btn = QPushButton("Save")
        cancel_btn = QPushButton("Cancel")

        save_btn.clicked.connect(self.save_credentials)
        cancel_btn.clicked.connect(self.reject)

        buttons.addWidget(save_btn)
        buttons.addWidget(cancel_btn)

        layout.addLayout(buttons)
        self.setLayout(layout)

    def save_credentials(self):
        email = self.email_edit.text().strip()
        password = self.password_edit.text().strip()

        if not email or not password:
            QMessageBox.warning(self, "Missing data", "Please enter both email and password.")
            return

        write_env_file(email, password)
        QMessageBox.information(self, "Saved", ".env updated with Tapo credentials.")
        self.accept()


def ensure_credentials(parent=None):
    """
    Ensure TAPO_USERNAME and TAPO_PASSWORD exist.
    If missing, open the credentials dialog.
    Returns True if credentials available, False otherwise.
    """
    if credentials_exist():
        return True

    dlg = CredentialsDialog(parent)
    result = dlg.exec()
    return result == QDialog.DialogCode.Accepted and credentials_exist()


# -----------------------------
# Zone Mapping UI
# -----------------------------

# "center" / "vcenter": horizontal / vertical line through the middle of the picture (strips only)
# "col1".."col12": vertical columns across the picture, for a strip zigzagging up and down a wall
BORDER_EDGES = ("bottom", "top", "left", "right", "center", "vcenter")
EDGES = BORDER_EDGES + COLUMN_EDGES
EDGE_LABELS = {"bottom": "Bottom", "top": "Top", "left": "Left", "right": "Right",
               "center": "H Center", "vcenter": "V Center",
               **{e: f"Col {i}" for i, e in enumerate(COLUMN_EDGES, 1)}}
EDGE_RGB = {
    "bottom": (80, 140, 255),
    "top": (255, 130, 80),
    "left": (255, 220, 80),
    "right": (80, 220, 130),
    "center": (190, 110, 255),
    "vcenter": (255, 100, 180),
}
# HSV approximations for device preview (hue, sat, val)
EDGE_HSV = {"bottom": (220, 80, 80), "top": (25, 80, 80), "left": (50, 80, 80), "right": (150, 80, 80),
            "center": (275, 70, 80), "vcenter": (330, 65, 85)}
# Columns: a rainbow from red (col 1, left) to violet (col 12, right)
for _i, _e in enumerate(COLUMN_EDGES):
    _hue = round(_i * 300 / max(1, COLUMN_COUNT - 1))
    _c = QColor.fromHsv(_hue % 360, 150, 235)
    EDGE_RGB[_e] = (_c.red(), _c.green(), _c.blue())
    EDGE_HSV[_e] = (_hue % 360, 85, 80)
HORIZONTAL_EDGES = ("top", "bottom", "center")


def zigzag_columns(segments, n_columns=COLUMN_COUNT, first_down=True, from_right=False):
    """Split consecutive strip segments into n_columns equal runs, left to right
    (right to left when from_right: the strip starts at the right of the screen).

    The strip runs down its first column, turns, runs up the next one and so on; returns
    (edge, segment list, reverse) per column. "reverse" = the run goes bottom -> top.
    Leftover segments (when the count does not divide evenly) go to the first columns.
    """
    segments = sorted(segments)
    n = len(segments)
    n_columns = min(n_columns, n)
    out = []
    pos = 0
    for i in range(n_columns):
        size = n // n_columns + (1 if i < n % n_columns else 0)
        run = segments[pos:pos + size]
        pos += size
        going_down = (i % 2 == 0) == first_down
        edge = COLUMN_EDGES[-1 - i] if from_right else COLUMN_EDGES[i]
        out.append((edge, run, not going_down))
    return out


class StripSelectWidget(QWidget):
    """Clickable visual strip. Click/drag to select ranges, click assigned to deselect."""

    selectionChanged = pyqtSignal()  # emitted when selection or assignments change

    def __init__(self, total=50, parent=None):
        super().__init__(parent)
        self._total = total
        self._assignments = {}  # seg_index -> edge name
        self._selected = set()  # currently selected segment indices
        self._drag_mode = None  # "select" or "deselect"
        self._hover = -1
        self.setMinimumHeight(56)
        self.setFixedHeight(56)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_assignments(self, assignments):
        self._assignments = dict(assignments)
        self.update()

    def get_selected(self):
        return sorted(self._selected)

    def clear_selection(self):
        self._selected.clear()
        self.update()

    def _seg_at(self, x):
        margin = 4
        seg_w = (self.width() - 2 * margin) / self._total
        idx = int((x - margin) / seg_w)
        return max(0, min(self._total - 1, idx))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        margin = 4
        bar_w = self.width() - 2 * margin
        bar_h = self.height() - 16
        seg_w = bar_w / self._total

        for i in range(self._total):
            x = margin + i * seg_w
            edge = self._assignments.get(i)
            in_sel = i in self._selected

            if in_sel:
                color = QColor(220, 230, 255)
                pen = QPen(QColor(255, 255, 255, 230), 1.5)
            elif edge:
                r, g, b = EDGE_RGB.get(edge, (80, 80, 80))
                color = QColor(r, g, b)
                pen = QPen(QColor(0, 0, 0, 50), 0.5)
            else:
                color = QColor(45, 50, 65)
                pen = QPen(QColor(0, 0, 0, 30), 0.5)

            if i == self._hover and not in_sel:
                color = color.lighter(130)

            p.setPen(pen)
            p.setBrush(QBrush(color))
            p.drawRoundedRect(QRectF(x, 4, seg_w - 1, bar_h), 2, 2)

        # Hover index label
        if 0 <= self._hover < self._total:
            p.setPen(QColor(200, 200, 255, 180))
            font = p.font()
            font.setPointSize(7)
            p.setFont(font)
            hx = margin + self._hover * seg_w
            edge = self._assignments.get(self._hover)
            label = f"{self._hover}"
            if edge:
                label += f" ({EDGE_LABELS.get(edge, edge)})"
            p.drawText(int(hx), int(4 + bar_h + 11), label)

        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            seg = self._seg_at(event.position().x())
            if seg in self._selected:
                self._drag_mode = "deselect"
                self._selected.discard(seg)
            else:
                self._drag_mode = "select"
                self._selected.add(seg)
            self.update()
            self.selectionChanged.emit()

    def mouseMoveEvent(self, event):
        seg = self._seg_at(event.position().x())
        self._hover = seg
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_mode:
            if self._drag_mode == "select":
                self._selected.add(seg)
            else:
                self._selected.discard(seg)
            self.selectionChanged.emit()
        self.update()

    def mouseReleaseEvent(self, event):
        self._drag_mode = None

    def leaveEvent(self, event):
        self._hover = -1
        self.update()


class MonitorPreviewWidget(QWidget):
    """Shows monitor outline with assigned segments on edges."""

    def __init__(self, total=50, parent=None):
        super().__init__(parent)
        self._total = total
        self._assignments = {}
        self._bars = (0.0, 0.0, 0.0, 0.0)  # black-bar fractions (top, bottom, left, right)
        self.setMinimumSize(280, 170)
        self.setFixedHeight(170)

    def set_assignments(self, assignments):
        self._assignments = dict(assignments)
        self.update()

    def set_bars(self, fracs):
        fracs = tuple(fracs)
        if fracs != self._bars:
            self._bars = fracs
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        margin = 28
        strip_t = 8
        mon = QRectF(margin, margin, self.width() - 2 * margin, self.height() - 2 * margin)

        # Monitor
        p.setPen(QPen(QColor(200, 200, 255, 100), 1))
        p.setBrush(QBrush(QColor(20, 24, 40, 80)))
        p.drawRoundedRect(mon, 6, 6)

        # Black bars (cropped away) and the active region the borders are sampled from
        top, bottom, left, right = self._bars
        active = QRectF(
            mon.left() + left * mon.width(), mon.top() + top * mon.height(),
            mon.width() * (1 - left - right), mon.height() * (1 - top - bottom),
        )
        if any(self._bars):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(0, 0, 0, 170)))
            for rect in (
                QRectF(mon.left(), mon.top(), mon.width(), active.top() - mon.top()),
                QRectF(mon.left(), active.bottom(), mon.width(), mon.bottom() - active.bottom()),
                QRectF(mon.left(), active.top(), active.left() - mon.left(), active.height()),
                QRectF(active.right(), active.top(), mon.right() - active.right(), active.height()),
            ):
                if rect.width() > 0 and rect.height() > 0:
                    p.drawRect(rect)
            p.setPen(QPen(QColor(200, 200, 255, 120), 1, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(active)

        p.setPen(QColor(200, 200, 255, 50))
        font = p.font()
        font.setPointSize(8)
        p.setFont(font)
        p.drawText(active.adjusted(0, 0, 0, -active.height() / 2 - 8), Qt.AlignmentFlag.AlignCenter, "Screen")

        # Group segments by edge and find contiguous runs
        edge_segs = {e: [] for e in EDGES}
        for s, e in sorted(self._assignments.items()):
            edge_segs[e].append(s)

        for edge, segs in edge_segs.items():
            if not segs:
                continue
            r, g, b = EDGE_RGB.get(edge, (80, 80, 80))
            color = QColor(r, g, b)
            total_on_edge = len(segs)

            for idx, _ in enumerate(segs):
                f0 = idx / total_on_edge
                f1 = (idx + 1) / total_on_edge
                p.setPen(QPen(QColor(0, 0, 0, 40), 0.5))
                p.setBrush(QBrush(color.lighter(100 + (idx % 2) * 12)))

                if edge == "bottom":
                    p.drawRect(QRectF(mon.left() + f0 * mon.width(), mon.bottom(), (f1 - f0) * mon.width(), strip_t))
                elif edge == "top":
                    p.drawRect(QRectF(mon.left() + f0 * mon.width(), mon.top() - strip_t, (f1 - f0) * mon.width(), strip_t))
                elif edge == "right":
                    p.drawRect(QRectF(mon.right(), mon.top() + f0 * mon.height(), strip_t, (f1 - f0) * mon.height()))
                elif edge == "left":
                    p.drawRect(QRectF(mon.left() - strip_t, mon.top() + f0 * mon.height(), strip_t, (f1 - f0) * mon.height()))
                elif edge == "center":
                    p.drawRect(QRectF(active.left() + f0 * active.width(), active.center().y() - strip_t / 2,
                                      (f1 - f0) * active.width(), strip_t))
                elif edge == "vcenter":
                    p.drawRect(QRectF(active.center().x() - strip_t / 2, active.top() + f0 * active.height(),
                                      strip_t, (f1 - f0) * active.height()))
                elif edge in COLUMN_EDGES:
                    # Middle of the column's band; drawn top (first segment) -> bottom
                    col_x = active.left() + (COLUMN_EDGES.index(edge) + 0.5) / COLUMN_COUNT * active.width()
                    col_w = min(strip_t, active.width() / COLUMN_COUNT * 0.6)
                    p.drawRect(QRectF(col_x - col_w / 2, active.top() + f0 * active.height(),
                                      col_w, (f1 - f0) * active.height()))

        # Edge labels
        p.setPen(QColor(200, 200, 255, 120))
        font.setPointSize(7)
        p.setFont(font)
        cx, cy = int(mon.center().x()), int(mon.center().y())
        p.drawText(cx - 16, int(mon.top() - strip_t - 2), "Top")
        p.drawText(cx - 16, int(mon.bottom() + strip_t + 12), "Bottom")
        p.drawText(int(mon.left() - strip_t - 20), cy + 4, "Left")
        p.drawText(int(mon.right() + strip_t + 3), cy + 4, "Right")

        p.end()


class ZoneMappingDialog(QDialog):
    """Interactive dialog: click segments on a visual strip, light them up IRL,
    then assign the selection to a screen edge."""

    def __init__(self, ip, device_type, mappings=None, total_segments=50, parent=None, letterbox_fracs=None):
        super().__init__(parent)
        self.setWindowTitle("Map Strip Zones")
        self.setMinimumWidth(520)
        self._total = total_segments
        self._device_type = device_type
        self._assignments = {}  # seg_index -> edge
        self._directions = {}  # (edge, start_seg) → bool (True = reversed)
        self._load_mappings(mappings)

        # Background event loop for device commands
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()
        self._dev = None

        # --- UI ---
        layout = QVBoxLayout()

        self._status = QLabel("Connecting to device for live preview...")
        self._status.setStyleSheet("opacity: 0.7;")
        layout.addWidget(self._status)

        # Saved mapping profiles
        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("Profile:"))
        self._profile_box = QComboBox()
        self._profile_box.setMinimumWidth(180)
        self._profile_box.setToolTip("Pick a saved profile to load its mapping")
        self._profile_box.activated.connect(self._on_profile_chosen)
        profile_row.addWidget(self._profile_box, 1)
        save_prof_btn = QPushButton("Save as…")
        save_prof_btn.setToolTip("Save the current mapping as a named profile")
        save_prof_btn.clicked.connect(self._save_profile)
        profile_row.addWidget(save_prof_btn)
        self._del_prof_btn = QPushButton("Delete")
        self._del_prof_btn.setToolTip("Delete the selected profile")
        self._del_prof_btn.clicked.connect(self._delete_profile)
        profile_row.addWidget(self._del_prof_btn)
        layout.addLayout(profile_row)
        self._reload_profiles()

        self._monitor = MonitorPreviewWidget(total_segments)
        if callable(letterbox_fracs):
            # Follow the crop in effect (auto detection changes it while TapoSync runs)
            self._monitor.set_bars(letterbox_fracs())
            self._bars_timer = QTimer(self)
            self._bars_timer.timeout.connect(lambda: self._monitor.set_bars(letterbox_fracs()))
            self._bars_timer.start(500)
        elif letterbox_fracs:
            self._monitor.set_bars(letterbox_fracs)
        layout.addWidget(self._monitor)

        strip_label = QLabel("Click & drag to select segments (they light up on the real strip). "
                             "H Center / V Center = a horizontal / vertical line through the middle "
                             "of the screen:")
        strip_label.setWordWrap(True)
        layout.addWidget(strip_label)

        self._strip = StripSelectWidget(total_segments)
        self._strip.set_assignments(self._assignments)
        self._strip.selectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self._strip)

        # Assign buttons
        edge_row = QHBoxLayout()
        edge_row.addWidget(QLabel("Assign to:"))
        for edge in BORDER_EDGES:
            btn = QPushButton(EDGE_LABELS[edge])
            r, g, b = EDGE_RGB[edge]
            btn.setStyleSheet(f"background-color: rgba({r},{g},{b},200); color: white; font-weight: bold;")
            btn.clicked.connect(lambda _, e=edge: self._assign_edge(e))
            edge_row.addWidget(btn)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._clear_selected)
        edge_row.addWidget(clear_btn)
        layout.addLayout(edge_row)

        # Vertical columns (strip zigzagging down and up a wall)
        col_row = QHBoxLayout()
        col_row.addWidget(QLabel(f"{COLUMN_COUNT} columns:"))
        self._col_box = QComboBox()
        for i, edge in enumerate(COLUMN_EDGES):
            self._col_box.addItem(EDGE_LABELS[edge], edge)
            self._col_box.setItemData(i, QColor(*EDGE_RGB[edge]), Qt.ItemDataRole.DecorationRole)
        self._col_box.setToolTip(f"Column 1 = left of the screen, {COLUMN_COUNT} = right")
        col_row.addWidget(self._col_box)
        col_assign_btn = QPushButton("Assign")
        col_assign_btn.setToolTip("Assign the selected segments to this column")
        col_assign_btn.clicked.connect(lambda: self._assign_edge(self._col_box.currentData()))
        col_row.addWidget(col_assign_btn)
        col_row.addSpacing(12)
        zig_btn = QPushButton(f"Zigzag ×{COLUMN_COUNT}")
        zig_btn.setToolTip(f"Split the selected segments (or the whole strip) into {COLUMN_COUNT} equal "
                           "columns, left to right, alternating down / up")
        zig_btn.clicked.connect(self._zigzag)
        col_row.addWidget(zig_btn)
        self._zig_side = QComboBox()
        self._zig_side.addItems(["starts right", "starts left"])
        self._zig_side.setToolTip("Side of the screen where the strip (its first segment) starts")
        col_row.addWidget(self._zig_side)
        self._zig_dir = QComboBox()
        self._zig_dir.addItems(["1st goes ↓", "1st goes ↑"])
        self._zig_dir.setToolTip("Direction of the strip in its first column (from its first segment)")
        col_row.addWidget(self._zig_dir)
        mirror_btn = QPushButton("⇆ Mirror")
        mirror_btn.setToolTip(f"Swap the column order of the current mapping: Col 1 ↔ Col {COLUMN_COUNT}, "
                              f"Col 2 ↔ Col {COLUMN_COUNT - 1}…")
        mirror_btn.clicked.connect(self._mirror_columns)
        col_row.addWidget(mirror_btn)
        col_row.addStretch(1)
        layout.addLayout(col_row)

        # Mapped groups (edge, range, direction + Flip), compact and scrollable so the
        # buttons below never get pushed off the window however many groups there are
        self._groups_widget = QWidget()
        self._groups_grid = QGridLayout(self._groups_widget)
        self._groups_grid.setContentsMargins(4, 2, 4, 2)
        self._groups_grid.setHorizontalSpacing(6)
        self._groups_grid.setVerticalSpacing(2)
        self._groups_scroll = QScrollArea()
        self._groups_scroll.setWidgetResizable(True)
        self._groups_scroll.setFrameShape(QFrame.Shape.StyledPanel)
        self._groups_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._groups_scroll.setWidget(self._groups_widget)
        layout.addWidget(self._groups_scroll)

        view_btn = QPushButton("View All Mappings on Strip")
        view_btn.clicked.connect(self._preview_all)
        layout.addWidget(view_btn)

        # Global reverse toggle
        rev_all_btn = QPushButton("Reverse Entire Strip Direction")
        rev_all_btn.clicked.connect(self._reverse_all)
        layout.addWidget(rev_all_btn)

        btns = QHBoxLayout()
        ok_btn = QPushButton("Save")
        ok_btn.setDefault(True)
        ok_btn.setToolTip("Keep this mapping for the device (then Save && Start in the main window)")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)

        self.setLayout(layout)
        self._refresh_ui()

        # Connect to device
        self._connect_device(ip, device_type)

    def _load_mappings(self, mappings):
        self._assignments.clear()
        self._directions.clear()
        for m in (mappings or []):
            for s in range(m.get("start", 0), m.get("end", 0) + 1):
                if 0 <= s < self._total:
                    self._assignments[s] = m.get("edge", "bottom")
            if m.get("reverse"):
                self._directions[(m["edge"], m["start"])] = True

    # --- profiles ---

    def _reload_profiles(self, select=None):
        self._profiles = load_zone_profiles()
        box = self._profile_box
        box.blockSignals(True)
        box.clear()
        box.addItem("— choose a profile —")
        for name in sorted(self._profiles, key=str.lower):
            prof_type = self._profiles[name]["type"]
            box.addItem(name if not prof_type or prof_type == self._device_type else f"{name} ({prof_type})",
                        name)
        idx = box.findData(select) if select else -1
        box.setCurrentIndex(max(idx, 0))
        box.blockSignals(False)
        self._del_prof_btn.setEnabled(bool(self._profiles))

    def _selected_profile(self):
        return self._profile_box.currentData()

    def _on_profile_chosen(self, _index):
        name = self._selected_profile()
        prof = self._profiles.get(name) if name else None
        if not prof:
            return
        self._load_mappings(_clean_mappings(prof["mappings"], self._total))
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._preview_all()
        note = ""
        if prof["type"] and prof["type"] != self._device_type:
            note = f" (made for {prof['type']}, adjusted to {self._total} segments)"
        self._status.setText(f"Loaded profile \"{name}\"{note}.")

    def _save_profile(self):
        mappings = self.get_mappings()
        if not mappings:
            QMessageBox.information(self, "Save profile", "Map some segments first.")
            return
        name, ok = QInputDialog.getText(self, "Save profile", "Profile name:",
                                        text=self._selected_profile() or "")
        name = name.strip()
        if not ok or not name:
            return
        profiles = load_zone_profiles()
        if name in profiles and QMessageBox.question(
                self, "Save profile", f"Replace the profile \"{name}\"?") != QMessageBox.StandardButton.Yes:
            return
        profiles[name] = {"type": self._device_type, "mappings": mappings}
        try:
            save_zone_profiles(profiles)
        except OSError as e:
            QMessageBox.warning(self, "Save profile", f"Could not save the profile: {e}")
            return
        self._reload_profiles(select=name)
        self._status.setText(f"Profile \"{name}\" saved.")

    def _delete_profile(self):
        name = self._selected_profile()
        if not name:
            QMessageBox.information(self, "Delete profile", "Choose a profile in the list first.")
            return
        if QMessageBox.question(self, "Delete profile",
                                f"Delete the profile \"{name}\"?") != QMessageBox.StandardButton.Yes:
            return
        profiles = load_zone_profiles()
        profiles.pop(name, None)
        try:
            save_zone_profiles(profiles)
        except OSError as e:
            QMessageBox.warning(self, "Delete profile", f"Could not delete the profile: {e}")
            return
        self._reload_profiles()
        self._status.setText(f"Profile \"{name}\" deleted.")

    def _connect_device(self, ip, device_type):
        async def _do():
            email, password = get_credentials()
            client = ApiClient(email, password)
            if device_type == "L920":
                self._dev = await client.l920(ip)
            elif device_type == "L930":
                self._dev = await client.l930(ip)
            if self._dev:
                await self._dev.on()

        def _done(future):
            try:
                future.result()
                QTimer.singleShot(0, lambda: self._status.setText(
                    "Connected! Select segments and assign to edges."))
                QTimer.singleShot(0, self._all_off)
            except Exception as e:
                # e is unbound after the except block, so format the text now
                text = f"Live preview unavailable ({e}). You can still map visually."
                log.warning("Zone preview: could not connect %s: %s", ip, e)
                QTimer.singleShot(0, lambda: self._status.setText(text))

        f = asyncio.run_coroutine_threadsafe(_do(), self._loop)
        f.add_done_callback(_done)

    def _send_strip(self, states):
        """Send a full-strip segment effect (50 states, one per segment)."""
        if not self._dev:
            return
        NONE_TYPE = SEGMENT_EFFECT_NONE

        async def _send():
            seg_ends = list(range(self._total))
            effect = SegmentEffect(
                name="Preview", type=NONE_TYPE, is_custom=True,
                enabled=True, brightness=100, display_colors=states[:4],
            ).with_segments(seg_ends).with_states(states)
            await self._dev.set_segment_effect(effect)

        asyncio.run_coroutine_threadsafe(_send(), self._loop)

    def _all_off(self):
        """Turn all segments off."""
        self._send_strip([(0, 1, 1, 0)] * self._total)

    def _on_selection_changed(self):
        selected = self._strip.get_selected()
        if not self._dev:
            return
        if selected:
            self._preview_highlight(selected)
        else:
            self._all_off()

    def _preview_highlight(self, selected):
        """Light up selected segments white, everything else off."""
        sel_set = set(selected)
        states = []
        for i in range(self._total):
            if i in sel_set:
                states.append((0, 1, 100, 0))  # Bright white
            else:
                states.append((0, 1, 1, 0))  # Off
        self._send_strip(states)

    def _preview_all(self):
        """Show all assigned edges with their colors on the real strip."""
        states = []
        for i in range(self._total):
            edge = self._assignments.get(i)
            if edge:
                h, s, v = EDGE_HSV.get(edge, (0, 0, 10))
                states.append((h, s, v, 0))
            else:
                states.append((0, 1, 1, 0))
        self._send_strip(states)

    def _assign_edge(self, edge):
        selected = self._strip.get_selected()
        if not selected:
            return
        for s in selected:
            self._assignments[s] = edge
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._all_off()

    def _zigzag(self):
        """Lay the selected segments (or all) out as COLUMN_COUNT vertical columns that alternate
        down / up, replacing whatever those segments were mapped to."""
        selected = self._strip.get_selected()
        segments = selected or list(range(self._total))
        if len(segments) < COLUMN_COUNT:
            QMessageBox.information(self, "Zigzag",
                                    f"Select at least {COLUMN_COUNT} segments (one per column).")
            return
        if not selected and self._assignments and QMessageBox.question(
                self, "Zigzag",
                f"Map the whole strip ({self._total} segments) as {COLUMN_COUNT} columns?\n"
                "This replaces the current mapping.") != QMessageBox.StandardButton.Yes:
            return
        if not selected:
            self._assignments.clear()
            self._directions.clear()
        first_down = self._zig_dir.currentIndex() == 0
        from_right = self._zig_side.currentIndex() == 0
        for edge, run, reverse in zigzag_columns(segments, COLUMN_COUNT, first_down, from_right):
            # A column replaces any earlier mapping to it
            for s in [s for s, e in self._assignments.items() if e == edge]:
                del self._assignments[s]
            for s in run:
                self._assignments[s] = edge
            for e, start, _end in self._get_groups():
                if e == edge:
                    self._directions[(e, start)] = reverse
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._preview_all()

    def _mirror_columns(self):
        """Col 1 <-> Col 12, Col 2 <-> Col 11...: the same runs, on the other side of the screen.
        Each run keeps its direction (the strip still goes down / up the same way there)."""
        mirror = dict(zip(COLUMN_EDGES, reversed(COLUMN_EDGES)))
        if not any(e in mirror for e in self._assignments.values()):
            QMessageBox.information(self, "Mirror", "No segments are mapped to columns yet.")
            return
        self._assignments = {s: mirror.get(e, e) for s, e in self._assignments.items()}
        self._directions = {(mirror.get(e, e), s): rev for (e, s), rev in self._directions.items()}
        self._strip.set_assignments(self._assignments)
        self._refresh_ui()
        self._preview_all()

    def _clear_selected(self):
        selected = self._strip.get_selected()
        if not selected:
            return
        for s in selected:
            self._assignments.pop(s, None)
        self._strip.set_assignments(self._assignments)
        self._strip.clear_selection()
        self._refresh_ui()
        self._all_off()

    def _reverse_all(self):
        """Toggle reverse on every group."""
        groups = self._get_groups()
        for edge, start, end in groups:
            if start == end:
                continue
            cur = self._directions.get((edge, start), False)
            self._directions[(edge, start)] = not cur
        self._refresh_ui()

    def _get_groups(self):
        """Get contiguous segment groups: list of (edge, start, end)."""
        groups = []
        for edge in EDGES:
            segs = sorted(s for s, e in self._assignments.items() if e == edge)
            if not segs:
                continue
            start = prev = segs[0]
            for s in segs[1:]:
                if s == prev + 1:
                    prev = s
                else:
                    groups.append((edge, start, prev))
                    start = prev = s
            groups.append((edge, start, prev))
        return groups

    def _refresh_ui(self):
        self._monitor.set_assignments(self._assignments)
        groups = self._get_groups()

        # Clear the old rows
        grid = self._groups_grid
        while grid.count():
            item = grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not groups:
            empty = QLabel("No segments mapped yet")
            empty.setStyleSheet("font-size: 11px;")
            grid.addWidget(empty, 0, 0)

        # One short entry per group, three per row: "■ Bottom 0–12  L→R [⇄]"
        cols = 3
        for i, (edge, start, end) in enumerate(groups):
            r, c = divmod(i, cols)
            red, green, blue = EDGE_RGB[edge]
            name = EDGE_LABELS.get(edge, edge)
            rng = f"{start}–{end}" if start != end else f"{start}"
            head = (f"<span style='color: rgb({red},{green},{blue});'>■</span> "
                    f"<b>{name}</b> {rng}")
            label = QLabel()
            label.setStyleSheet("font-size: 11px;")
            grid.addWidget(label, r, c * 3)
            if start == end:
                label.setText(head)  # single segment: no direction
                continue
            fwd, rev = ("L→R", "R→L") if edge in HORIZONTAL_EDGES else ("T→B", "B→T")
            label.setToolTip("Direction on screen: L/R = left/right, T/B = top/bottom")

            def _set_text(lbl=label, h=head, f=fwd, rv=rev, e=edge, s=start):
                lbl.setText(f"{h} &nbsp;{rv if self._directions.get((e, s), False) else f}")

            _set_text()
            btn = QPushButton("⇄")
            btn.setFixedWidth(28)
            btn.setToolTip("Flip direction")

            def _flip(_, e=edge, s=start, upd=_set_text):
                self._directions[(e, s)] = not self._directions.get((e, s), False)
                upd()

            btn.clicked.connect(_flip)
            grid.addWidget(btn, r, c * 3 + 1)
        # Spacer columns between the entries of a row
        for c in range(cols - 1):
            grid.setColumnMinimumWidth(c * 3 + 2, 16)
        grid.setColumnStretch(cols * 3, 1)

        # Show at most ~4 rows, scroll for the rest
        rows = max(1, -(-len(groups) // cols))
        row_h = 30
        self._groups_scroll.setFixedHeight(min(rows, 4) * row_h + 8)

    def get_mappings(self):
        if not self._assignments:
            return []
        mappings = []
        for edge, start, end in self._get_groups():
            m = {"start": start, "end": end, "edge": edge}
            if self._directions.get((edge, start), False):
                m["reverse"] = True
            mappings.append(m)
        return sorted(mappings, key=lambda m: m["start"])

    def done(self, result):
        self._loop.call_soon_threadsafe(self._loop.stop)
        super().done(result)


# -----------------------------
# Black bars (letterbox / pillarbox)
# -----------------------------

# (label, mode) shown in the main-window combo and the tray "Black bars" submenu
LETTERBOX_OPTIONS = [
    ("Off", letterbox.MODE_OFF),
    ("1.85:1", letterbox.preset_mode("1.85:1")),
    ("2.00:1", letterbox.preset_mode("2.00:1")),
    ("2.35:1", letterbox.preset_mode("2.35:1")),
    ("2.39:1 / 2.40:1", letterbox.preset_mode("2.39:1")),
    ("4:3 (pillarbox)", letterbox.preset_mode("4:3")),
    ("Custom…", letterbox.MODE_CUSTOM),
    ("Auto", letterbox.MODE_AUTO),
]
LETTERBOX_MODES = [mode for _, mode in LETTERBOX_OPTIONS]

CAPTURE_OPTIONS = [
    ("Auto (DXGI, GDI fallback)", capture.CAPTURE_AUTO),
    ("DXGI (GPU)", capture.CAPTURE_DXGI),
    ("GDI (compatible)", capture.CAPTURE_GDI),
]
CAPTURE_MODES = [mode for _, mode in CAPTURE_OPTIONS]

SMOOTHING_OPTIONS = [("Off", "off"), ("Low", "low"), ("Medium", "medium"), ("High", "high")]
SMOOTHING_MODES = [mode for _, mode in SMOOTHING_OPTIONS]
assert set(SMOOTHING_MODES) == set(SMOOTHING_LEVELS)

MODE_OPTIONS = [
    ("Películas y videos musicales", MODE_VIDEO),
    ("Imágenes suaves", MODE_SOFT),
    ("Música: ecualizador gráfico", MODE_MUSIC),
    ("Navidad", MODE_XMAS),
]
MODE_KEYS = [mode for _, mode in MODE_OPTIONS]
assert set(MODE_KEYS) == set(MODES)

RESPONSE_OPTIONS = [("Rápida", RESPONSE_FAST), ("Equilibrada", RESPONSE_BALANCED), ("Suave", RESPONSE_SMOOTH)]
RESPONSE_KEYS = [key for _, key in RESPONSE_OPTIONS]
assert set(RESPONSE_KEYS) == set(RESPONSES)

COLOR_OPTIONS = [("Natural", "natural"), ("Vivos", "vivid")]
COLOR_KEYS = [key for _, key in COLOR_OPTIONS]
assert set(COLOR_KEYS) == set(COLOR_WEIGHTINGS)


class LetterboxDialog(QDialog):
    """Custom black-bar crop: four percentages of the captured screen."""

    def __init__(self, fracs=(0.0, 0.0, 0.0, 0.0), parent=None):
        super().__init__(parent)
        self.setWindowTitle("Custom black bars")
        self.setMinimumWidth(300)

        layout = QVBoxLayout()
        hint = QLabel("Black bar size as % of the screen. Borders are sampled inside the remaining area.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = QFormLayout()
        self._spins = {}
        for side, frac in zip(letterbox.SIDES, fracs):
            spin = QDoubleSpinBox()
            spin.setRange(0.0, letterbox.MAX_BAR_FRAC * 100)
            spin.setSingleStep(0.5)
            spin.setDecimals(1)
            spin.setSuffix(" %")
            spin.setValue(round(frac * 100, 1))
            self._spins[side] = spin
            form.addRow(f"{side.capitalize()}:", spin)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        ok_btn = QPushButton("OK")
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(ok_btn)
        buttons.addWidget(cancel_btn)
        layout.addLayout(buttons)
        self.setLayout(layout)

    def _on_ok(self):
        v = {s: spin.value() for s, spin in self._spins.items()}
        max_pair = (1 - letterbox.MIN_ACTIVE_FRAC) * 100
        if v["top"] + v["bottom"] > max_pair or v["left"] + v["right"] > max_pair:
            QMessageBox.warning(
                self, "Black bars",
                f"Top + Bottom and Left + Right must each be at most {max_pair:.0f} % "
                f"(at least {letterbox.MIN_ACTIVE_FRAC * 100:.0f} % of the screen must remain).",
            )
            return
        self.accept()

    def get_config(self):
        cfg = {"mode": letterbox.MODE_CUSTOM}
        cfg.update({s: spin.value() / 100.0 for s, spin in self._spins.items()})
        return letterbox.normalize_config(cfg)


# -----------------------------
# Device Row Widget
# -----------------------------

class DeviceRow(QWidget):
    _search_done = pyqtSignal(list)  # discovery thread -> GUI thread

    def __init__(self, ip="", model="Generic", mappings=None, edge="all", parent=None, mac=""):
        super().__init__(parent)

        self._mappings = mappings or []
        self._edge = edge
        self.mac = discovery.normalize_mac(mac)
        self._search_done.connect(self._show_found)

        ip = str(ip)
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)

        self.ip_box = QLineEdit()
        self.ip_box.setPlaceholderText("Device IP")
        self.ip_box.setText(ip)
        self.ip_box.textEdited.connect(self._ip_typed)
        self._update_ip_tooltip()

        self.find_btn = QPushButton("Find")
        self.find_btn.setToolTip("Search the network for Tapo lights and pick one "
                                 "(it is then followed by its MAC address if its IP changes)")
        self.find_btn.clicked.connect(self._search)

        self.type_box = QComboBox()
        self.type_box.addItems(DEVICE_TYPES)
        if model in DEVICE_TYPES:
            self.type_box.setCurrentText(model)
        else:
            self.type_box.setCurrentText("Generic")

        self.map_btn = QPushButton("Map Zones")
        self.map_btn.setToolTip("Map strip segments to screen edges")
        self.map_btn.clicked.connect(self._open_mapping_dialog)

        self.edge_box = QComboBox()
        self.edge_box.addItems(["All", "Bottom", "Top", "Left", "Right"])
        edge_idx = {"all": 0, "bottom": 1, "top": 2, "left": 3, "right": 4}.get(edge, 0)
        self.edge_box.setCurrentIndex(edge_idx)
        self.edge_box.setToolTip("Screen edge this bulb samples color from")

        self.delete_btn = QPushButton("✕")
        self.delete_btn.setFixedWidth(32)

        layout.addWidget(self.ip_box)
        layout.addWidget(self.find_btn)
        layout.addWidget(self.type_box)
        layout.addWidget(self.map_btn)
        layout.addWidget(self.edge_box)
        layout.addWidget(self.delete_btn)
        self.setLayout(layout)

        self.type_box.currentTextChanged.connect(self._update_controls)
        self._update_controls()

    def _update_ip_tooltip(self):
        self.ip_box.setToolTip(f"MAC {self.mac}: the IP is updated by itself if the router changes it"
                               if self.mac else "Device IP (use Find to look it up)")

    def _ip_typed(self, _text):
        # A hand-typed IP may be another device: forget the MAC until the next search
        if self.mac:
            self.mac = ""
            self._update_ip_tooltip()

    def set_found_address(self, ip):
        self.ip_box.setText(ip)

    def _search(self):
        self.find_btn.setEnabled(False)
        self.find_btn.setText("Searching…")

        def worker():
            try:
                found = discovery.discover_sync()
            except Exception as e:
                log.warning("Find: %s", e)
                found = []
            self._search_done.emit(found)

        threading.Thread(target=worker, daemon=True).start()

    def _show_found(self, found):
        self.find_btn.setEnabled(True)
        self.find_btn.setText("Find")
        if not found:
            QMessageBox.information(self, "Find", "No Tapo lights answered on this network.\n\n"
                                    "Check that they are on and on the same Wi-Fi as this PC.")
            return
        menu = QMenu(self)
        for dev in found:
            typ = dev.matches_type(DEVICE_TYPES)
            action = menu.addAction(dev.label() + ("" if typ else "  (not supported)"))
            action.setEnabled(typ is not None)
            action.triggered.connect(lambda _, d=dev, t=typ: self._pick(d, t))
        menu.exec(self.find_btn.mapToGlobal(self.find_btn.rect().bottomLeft()))

    def _pick(self, dev, typ):
        self.ip_box.setText(dev.ip)
        if self.mac != dev.mac:
            self.mac = dev.mac
        self._update_ip_tooltip()
        if typ and typ != self.type_box.currentText():
            self.type_box.setCurrentText(typ)

    def _update_controls(self):
        is_strip = self.type_box.currentText() in ZONE_DEVICE_TYPES
        self.map_btn.setVisible(is_strip)
        self.edge_box.setVisible(not is_strip)
        if is_strip:
            self._edge = "all"
        else:
            self._mappings = []

    def _open_mapping_dialog(self):
        ip = self.ip_box.text().strip()
        device_type = self.type_box.currentText()
        total = STRIP_SEGMENTS.get(device_type, 50)
        win = self.window()
        fracs = win.current_letterbox_fracs if hasattr(win, "current_letterbox_fracs") else None
        dlg = ZoneMappingDialog(ip, device_type, self._mappings, total, self, letterbox_fracs=fracs)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._mappings = dlg.get_mappings()

    def get_data(self):
        data = {
            "ip": self.ip_box.text().strip(),
            "type": self.type_box.currentText(),
        }
        if self._mappings:
            data["mappings"] = self._mappings
        edge = ["all", "bottom", "top", "left", "right"][self.edge_box.currentIndex()]
        data["edge"] = edge
        if self.mac:
            data["mac"] = self.mac
        return data


# -----------------------------
# Ambilight Controller (worker)
# -----------------------------

class AmbilightController(QObject):
    status_message = pyqtSignal(str, bool)  # (message, is_error)
    started = pyqtSignal()
    stopped = pyqtSignal()
    stats_message = pyqtSignal(str)  # one-line loop timing summary, ~1/s
    crop_message = pyqtSignal(str)   # black-bar crop in effect (capture thread -> UI)
    capture_message = pyqtSignal(str)  # capture backend in use, "" when stopped (capture thread -> UI)
    device_moved = pyqtSignal(str, str)  # (mac, new ip): a device was found at a new address

    def __init__(self):
        super().__init__()
        self.thread = None
        self.stop_event = None
        self.print_stats = load_show_stats()
        self._letterbox_lock = threading.Lock()
        self._letterbox_cfg = load_letterbox()
        self._letterbox_gen = 0
        self._applied_fracs = None  # crop fractions in effect while capturing (None = stopped)
        self._capture_lock = threading.Lock()
        self._capture_mode = load_capture()
        self._capture_gen = 0
        tuning = load_tuning()
        # Both are read by every device_sender loop iteration
        self.smoothing = tuning["smoothing"]
        self.mode = tuning["mode"]
        self.music_effect = tuning["music_effect"]
        self.xmas_scene = tuning["xmas_scene"]
        self.music_palette = tuning["music_palette"]
        # Read by every device_sender iteration: the sliders act while running
        self.min_brightness = tuning["min_brightness"]
        self.dark_boost = tuning["dark_boost"]
        # Read by every device_sender iteration / every captured frame
        self.hold_flashes = tuning["hold_flashes"]
        self.color_weighting = tuning["color_weighting"]
        self.response = tuning["response"]

    def set_response(self, response):
        self.response = normalize_response(response)

    def set_hold_flashes(self, enabled):
        self.hold_flashes = bool(enabled)

    def set_color_weighting(self, weighting):
        self.color_weighting = normalize_color_weighting(weighting)

    def set_brightness_controls(self, min_brightness, dark_boost):
        self.min_brightness = min(max(float(min_brightness), 0.0), float(MIN_BRIGHTNESS_MAX))
        self.dark_boost = min(max(float(dark_boost), 0.0), float(DARK_BOOST_MAX))

    def set_xmas_scene(self, scene):
        self.xmas_scene = normalize_scene(scene)

    def set_music_effect(self, effect):
        self.music_effect = normalize_effect(effect)

    def set_music_palette(self, palette):
        self.music_palette = normalize_palette(palette)

    def set_mode(self, mode):
        """Change the image mode; running device senders pick it up on their next frame."""
        self.mode = normalize_mode(mode)

    def set_smoothing(self, level):
        """Change the smoothing level; running device senders pick it up on their next frame."""
        self.smoothing = normalize_smoothing(level)

    def set_capture(self, mode):
        """Change the capture backend preference; a running capture thread reopens with it."""
        mode = capture.normalize_capture(mode)
        with self._capture_lock:
            if mode != self._capture_mode:
                self._capture_mode = mode
                self._capture_gen += 1

    def _capture_snapshot(self):
        with self._capture_lock:
            return self._capture_gen, self._capture_mode

    def set_letterbox(self, cfg):
        """Update the black-bar config; a running capture thread applies it on its next frame."""
        cfg = letterbox.normalize_config(cfg)
        with self._letterbox_lock:
            self._letterbox_cfg = cfg
            self._letterbox_gen += 1

    def _letterbox_snapshot(self):
        with self._letterbox_lock:
            return self._letterbox_gen, self._letterbox_cfg

    def _set_applied_fracs(self, fracs):
        with self._letterbox_lock:
            self._applied_fracs = fracs

    def applied_letterbox_fracs(self):
        """Crop fractions the capture thread is applying now (incl. auto), or None if not capturing."""
        with self._letterbox_lock:
            return self._applied_fracs

    def start(self, config, monitor_index=0):
        previous = None
        # Stop previous run if active
        if self.thread and self.thread.is_alive():
            self.stop(join=True)
            if self.thread.is_alive():
                # Still turning devices off: the new worker waits for it (off the GUI thread)
                previous = self.thread

        if not config:
            self.status_message.emit("No devices configured. Add at least one device.", True)
            return

        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._worker,
            args=(config, self.stop_event, monitor_index, previous),
            name="TapoSync-worker",
            daemon=True
        )
        self.thread.start()
        self.started.emit()
        self.status_message.emit("TapoSync started.", False)
        log.info("TapoSync thread started")

    def stop(self, join=False):
        """Signal the worker to stop; join=True waits at most STOP_JOIN_TIMEOUT_S."""
        if self.stop_event:
            self.stop_event.set()
        if join and self.thread is not None:
            self.thread.join(STOP_JOIN_TIMEOUT_S)
            if self.thread.is_alive():
                log.info("TapoSync worker still shutting down in the background")
        self.stopped.emit()
        self.status_message.emit("TapoSync stopped.", False)
        log.info("TapoSync stopped")

    def is_busy(self):
        """True while a worker thread (possibly still turning devices off) is alive."""
        return self.thread is not None and self.thread.is_alive()

    async def _run(self, config, stop_event, monitor_index=0):
        # Reload env in case it changed
        load_dotenv(_runtime_path(".env"), override=True)
        email, password = get_credentials()
        if not email or not password:
            msg = "Missing Tapo credentials. Open “Credentials” and add your Tapo account."
            self.status_message.emit(msg, True)
            return

        try:
            client = ApiClient(email, password)
        except Exception as e:
            msg = f"Failed to create Tapo client. Check email/password in Credentials.\nDetails: {e}"
            self.status_message.emit(msg, True)
            return

        devices = []
        failed_ips = []

        # Network search, shared by every device and done at most once per DISCOVERY_MIN_GAP_S
        disc_lock = asyncio.Lock()
        disc_cache = {"at": None, "found": {}}

        async def search_network(max_age=DISCOVERY_MIN_GAP_S):
            async with disc_lock:
                at = disc_cache["at"]
                if at is None or time.monotonic() - at > max_age:
                    found = await discover_devices(DISCOVERY_TIMEOUT_S)
                    disc_cache.update(at=time.monotonic(), found={f.mac: f for f in found})
                    log.info("Network search: %d Tapo device(s) found", len(found))
                return disc_cache["found"]

        def moved(mac, old_ip, new_ip):
            log.info("Device %s moved: %s -> %s", mac, old_ip, new_ip)
            try:
                update_device_address(mac, new_ip)
            except OSError as e:
                log.warning("Could not save the new IP of %s: %s", mac, e)
            self.device_moved.emit(mac, new_ip)
            self.status_message.emit(f"Device found at its new IP {new_ip} (was {old_ip}).", False)

        async def learn_macs():
            """Devices saved without a MAC learn it once (in the background), so they can be
            followed later if their IP changes."""
            try:
                by_ip = {f.ip: f for f in (await search_network()).values()}
            except Exception as e:
                log.debug("MAC lookup failed: %s", e)
                return
            for d in config:
                f = by_ip.get(d.get("ip"))
                if f and not d.get("mac"):
                    d["mac"] = f.mac
                    for entry in devices:
                        if entry["ip"] == f.ip:
                            entry["mac"] = f.mac
                    try:
                        remember_device_mac(f.ip, f.mac)
                    except OSError as e:
                        log.warning("Could not save the MAC of %s: %s", f.ip, e)

        # Connect each configured device
        for d in config:
            if stop_event.is_set():
                break
            ip = d.get("ip", "")
            typ = d.get("type", "Generic")
            mappings = d.get("mappings", [])
            mac = d.get("mac", "")
            if not ip and not mac:
                continue

            try:
                try:
                    if not ip:
                        raise ConnectionError("no IP saved")
                    dev = await asyncio.wait_for(connect_device(client, typ, ip), DEVICE_CONNECT_TIMEOUT_S)
                except Exception:
                    # The router may have given it a new IP: look it up by MAC
                    found = (await search_network()).get(mac) if mac else None
                    if not found or found.ip == ip:
                        raise
                    dev = await asyncio.wait_for(connect_device(client, typ, found.ip), DEVICE_CONNECT_TIMEOUT_S)
                    moved(mac, ip, found.ip)
                    ip = d["ip"] = found.ip
                total_segments = STRIP_SEGMENTS.get(typ, 0)
                bulb_edge = d.get("edge", "all")
                devices.append({
                    "dev": dev, "type": typ, "ip": ip, "mac": mac,
                    "mappings": mappings, "total_segments": total_segments,
                    "edge": bulb_edge,
                })
                if mappings:
                    n_mapped = sum(m.get("end", 0) - m.get("start", 0) + 1 for m in mappings)
                    log.info("Connected: %s (%s, %d mapped segments)", ip, typ, n_mapped)
                else:
                    log.info("Connected: %s (%s, edge=%s)", ip, typ, bulb_edge)

            except Exception as e:
                log.warning("Failed to connect %s (%s): %s", ip, typ, error_text(e))
                failed_ips.append(ip)

        if stop_event.is_set():
            await turn_off_devices(devices)
            return

        if failed_ips and devices:
            msg = (
                "Some devices could not be reached:\n"
                + "\n".join(f" - {ip}" for ip in failed_ips)
                + "\n\nCheck their IPs, models, and that they are powered on."
            )
            self.status_message.emit(msg, True)

        if not devices:
            msg = "No devices connected. Check IPs, models, Wi-Fi, and that the devices are online."
            if failed_ips:
                msg += "\n\nFailed IPs:\n" + "\n".join(f" - {ip}" for ip in failed_ips)
            self.status_message.emit(msg, True)
            return

        log.info("TapoSync running with devices:")
        for d in config:
            log.info(" - %s (%s)", d.get("ip", ""), d.get("type", ""))

        # Static per-device plans: strips with mappings get (edge, seg_list, reverse) groups
        plans = []
        for idx, entry in enumerate(devices):
            groups = None
            mappings = entry.get("mappings", [])
            if mappings and entry["type"] in ZONE_DEVICE_TYPES:
                g = []
                for m in mappings:
                    start, end = m.get("start", 0), m.get("end", 0)
                    segs = list(range(start, end + 1))
                    if segs:
                        g.append((m.get("edge", "bottom"), segs, m.get("reverse", False)))
                groups = tuple(g) or None
            plans.append(DevicePlan(
                index=idx,
                total_segments=entry.get("total_segments", 50),
                groups=groups,
                bulb_edge=entry.get("edge", "all"),
            ))

        stats = LoopStats()
        tuning = load_tuning()
        hue_eps, sv_eps, keepalive_s = tuning["hue_eps"], tuning["sv_eps"], tuning["keepalive_s"]
        gamma, fixed_effect_id = tuning["gamma"], tuning["fixed_effect_id"]
        hw_transition, transition_ms = tuning["hw_transition"], int(tuning["transition_ms"])
        debug_env = debug_env_enabled()
        perf = time.perf_counter
        bus = LatestFrame(FLASH_WINDOW_S)

        capture_thread = threading.Thread(
            target=self._capture_loop,
            args=(bus, plans, stats, stop_event, monitor_index, tuning["boost_priority"],
                  tuple(t * tuning["spread"] for t in SPREAD_TAPS),
                  {"column_spatial": tuning["column_blend"], "column_overlap": tuning["column_overlap"],
                   "column_spread": tuple(t * tuning["column_spread"] for t in SPREAD_TAPS)}),
            name="TapoSync-capture",
            daemon=True,
        )
        capture_thread.start()
        # System sound for the music mode; it opens the sound device only in that mode
        audio_engine = AudioEngine(lambda: self.mode == MODE_MUSIC and not stop_event.is_set())
        audio_engine.start()
        music_lead = tuning["music_lead"]

        start_time = perf()
        last_ok = [start_time] * len(devices)  # last successful send (a session refresh doesn't count)
        warned = [False] * len(devices)        # "not responding" notice shown for this outage

        def build_payload(entry, idx, vals, off, transition=0):
            """Turn final integer rows (values Nx3, off mask N) into a device coroutine factory.

            transition: ms the strip takes to fade to these colors (only with hw_transition).
            """
            dev = entry["dev"]
            rows = vals.astype(np.intp).tolist()
            if plans[idx].groups:
                states = [OFF_STATE if o else (h, sat, v, 0)
                          for (h, sat, v), o in zip(rows, off.tolist())]
                if hw_transition:
                    sequence = [st[:3] for st in states]
                    effect = (
                        LightingEffect(
                            name="TapoSync",
                            type=LightingEffectType.Static,
                            is_custom=True,
                            enabled=True,
                            brightness=100,
                            display_colors=sequence[:4],
                        )
                        .with_segments(list(range(plans[idx].total_segments)))
                        .with_sequence(sequence)
                        .with_expansion_strategy(1)
                        .with_duration(0)
                        .with_repeat_times(0)
                        .with_init_states([])
                        .with_transition(transition)
                    )
                    if fixed_effect_id:
                        effect = effect.with_id(f"{EFFECT_ID_PREFIX}{idx:012x}")
                    return lambda: dev.set_lighting_effect(effect)
                effect = SegmentEffect(
                    name="TapoSync",
                    type=SEGMENT_EFFECT_NONE,
                    is_custom=True,
                    enabled=True,
                    brightness=100,
                    display_colors=states[:4],
                ).with_segments(list(range(plans[idx].total_segments))).with_states(states)
                if fixed_effect_id:
                    # The default is a random id per object, i.e. a "new effect" every frame
                    effect = effect.with_id(f"{EFFECT_ID_PREFIX}{idx:012x}")
                return lambda: dev.set_segment_effect(effect)
            b_hue, b_sat, b_bri = rows[0]
            # Single combined call: hue + saturation + brightness
            return lambda: dev.set().hue_saturation(b_hue, b_sat).brightness(b_bri).send(dev)

        async def device_sender(idx):
            """Send the newest frame to one device; at most one request in flight.

            Frames that don't change the color noticeably are skipped, but the last
            payload is resent every keepalive_s to keep the session/control alive.
            """
            entry = devices[idx]
            ip = entry["ip"]
            entry["failures"] = 0  # consecutive failed attempts; only a successful send resets it
            needs_reconnect = False
            retry_at = 0.0         # while failing, next attempt not before this
            seen = -1
            latest = None       # newest FrameColors received
            last_sent = None    # (values, off) of the last successful send (None = force)
            last_sent_at = 0.0
            smoother = AdaptiveSmoother()
            seen_jumps = None   # jump counters already handed to the smoother
            is_strip = bool(plans[idx].groups)
            blur = None
            if is_strip:
                mapped = np.zeros(plans[idx].total_segments, dtype=bool)
                trail = np.full(plans[idx].total_segments, tuning["trail_s"])
                for edge, seg_list, _ in plans[idx].groups:
                    segs = [k for k in seg_list if 0 <= k < len(mapped)]
                    mapped[segs] = True
                    if edge in COLUMN_EDGES:
                        # Short trails: a column has few segments, a long one smears it
                        trail[segs] = min(tuning["trail_s"], tuning["column_trail_s"])
                smoother.trail = trail if np.ptp(trail) > 0 else tuning["trail_s"]
                blur = blur_matrix(mapped, tuning["soft_blur"])
            soft_smoother = SoftSmoother(tuning["soft_s"], blur)
            visualizer = MusicVisualizer(mapped if is_strip else np.ones(1, dtype=bool))
            christmas = ChristmasLights(mapped if is_strip else np.ones(1, dtype=bool))
            send_s = 0.25       # running average of this device's send time (music lead)
            # "Retener destellos": rows of the frames seen since the last send
            sent_ver = None     # version of the frame of the last successful send
            sent_cuts = 0       # its scene-cut counter
            sent_rows = None    # (values, off) sent then, before smoothing (screen colors)
            frame_rows = {}     # version -> (values, off) cache of the kept frames
            cut_pending = True  # a scene cut not shown yet: the next send must not fade
            seen_cuts = 0
            # "Respuesta": capture time of the oldest urgent change not sent yet, and whether
            # a gradual change is being held back (it is sent by profile.max_s at the latest)
            urgent_since = None
            held_back = False
            frame_ready = bus.subscribe(asyncio.get_running_loop())
            while not stop_event.is_set():
                wait_s = 0.5
                profile = (RESPONSE_PROFILES.get(self.response)
                           if self.mode in (MODE_VIDEO, MODE_SOFT) else None)
                keep_s = keepalive_s
                if profile:
                    # Longer, but well under the "not responding" notice, which needs sends
                    keep_s = max(keepalive_s, min(profile.keepalive_s, DEVICE_LOST_S / 2.0))
                if latest is not None:
                    next_due = retry_at if entry["failures"] else last_sent_at + keep_s
                    if held_back and profile is not None and not entry["failures"]:
                        next_due = min(next_due, last_sent_at + profile.max_s)
                    animating = (smoother.ramping or soft_smoother.ramping
                                 or self.mode in (MODE_MUSIC, MODE_XMAS))
                    if animating and not entry["failures"]:
                        next_due = min(next_due, perf() + RAMP_POLL_S)  # finish the fade
                    wait_s = max(0.01, min(wait_s, next_due - perf()))
                # Clear before checking: a publish after the check sets the event again
                frame_ready.clear()
                ver, colors = bus.take_newer(seen)
                if colors is None:
                    try:
                        await asyncio.wait_for(frame_ready.wait(), wait_s)
                    except TimeoutError:
                        pass
                    ver, colors = bus.take_newer(seen)
                if ver != seen and colors is not None:
                    seen = ver
                    latest = colors
                    is_new = True
                elif latest is not None:
                    colors = latest
                    is_new = False
                else:
                    continue

                if entry["failures"] and perf() < retry_at:
                    continue
                if needs_reconnect:
                    # Full reconnect (new handshake + on), e.g. after the bulb lost power
                    try:
                        entry["dev"] = await asyncio.wait_for(
                            connect_device(client, entry["type"], ip), DEVICE_CONNECT_TIMEOUT_S
                        )
                        needs_reconnect = False
                        log.info("Reconnected: %s", ip)
                    except Exception as e:
                        entry["failures"] += 1
                        retry_at = perf() + DEVICE_RETRY_S
                        log.debug("Reconnect %s failed: %s", ip, error_text(e))
                        if entry.get("mac") and entry["failures"] >= 3:
                            # Still unreachable: maybe the router gave it a new IP
                            found = (await search_network()).get(entry["mac"])
                            if found and found.ip != ip:
                                moved(entry["mac"], ip, found.ip)
                                ip = entry["ip"] = found.ip
                                retry_at = 0.0
                        continue

                # A newer frame may have arrived meanwhile (e.g. during a reconnect): use it
                ver, newer = bus.take_newer(seen)
                if newer is not None:
                    seen, latest, colors, is_new = ver, newer, newer, True
                rows = device_rows(colors, idx)
                if rows is None:
                    continue
                vals, off = rows
                eps = (hue_eps, sv_eps)
                held = None
                jumps = colors.jump_counts[idx] if colors.jump_counts else None
                jump = None
                if jumps is not None and seen_jumps is not None and jumps.shape == seen_jumps.shape:
                    jump = jumps != seen_jumps
                seen_jumps = jumps
                # Only whole-scene cuts skip the strip's fade: an object moving along the
                # border also makes a few rows jump, and there the fade is what links the steps
                cuts = colors.cut_counts[idx] if colors.cut_counts else 0
                if cuts != seen_cuts:
                    seen_cuts = cuts
                    cut_pending = new_cut = True
                else:
                    new_cut = False
                soft = self.mode == MODE_SOFT
                music = self.mode == MODE_MUSIC
                festive = self.mode == MODE_XMAS
                tau = SMOOTHING_TAU[self.smoothing]
                if self.mode == MODE_VIDEO and self.hold_flashes and sent_ver is not None:
                    # A flash shown and gone while the previous request was in flight would
                    # never reach the device: send the most striking frame of each row instead
                    window = []     # (scene-cut counter, rows) of the frames in between
                    for v_old, frame in bus.recent_since(sent_ver):
                        if v_old >= seen:
                            continue
                        if v_old not in frame_rows:
                            frame_rows[v_old] = device_rows(frame, idx)
                        if frame_rows[v_old] is not None:
                            window.append((frame.cut_counts[idx] if frame.cut_counts else 0, frame_rows[v_old]))
                    if cuts != sent_cuts:
                        # After a real cut only the new scene counts (the old one would delay
                        # the cut). When the picture is back to how the sent scene last looked,
                        # the cuts in between were a flash, exactly what must not be lost.
                        before = [r for c, r in window if c == sent_cuts]
                        if not same_scene((vals, off), before[-1] if before else sent_rows):
                            window = [(c, r) for c, r in window if c == cuts]
                    history = [r for _, r in window]
                    vals, off, held = pick_flashes((vals, off), history, (sent_rows,))
                    if held.any():
                        jump = held if jump is None else (jump | held)
                    else:
                        held = None
                if len(frame_rows) > 4 * MAX_CAPTURE_FPS * FLASH_WINDOW_S:
                    # No send for a while: forget what the bus no longer keeps either
                    oldest = seen - 2 * MAX_CAPTURE_FPS * FLASH_WINDOW_S
                    frame_rows = {v: r for v, r in frame_rows.items() if v > oldest}
                screen_rows = (vals, off)
                if not soft:
                    soft_smoother.reset()
                if festive:
                    # Christmas lights: their own animation, independent of the screen
                    smoother.reset()
                    vals, off = christmas.render(self.xmas_scene, perf())
                    eps = (min(hue_eps, RAMP_HUE_EPS), min(sv_eps, RAMP_SV_EPS))
                elif music:
                    # The effect animates itself: no smoothing, every step is sent
                    smoother.reset()
                    visualizer.advance(audio_engine.since(visualizer.last_t))
                    vals, off = visualizer.render(
                        self.music_effect, self.music_palette, audio_engine.latest(), perf(),
                        lead=send_s * music_lead, screen=(vals, off))
                    eps = (min(hue_eps, RAMP_HUE_EPS), min(sv_eps, RAMP_SV_EPS))
                elif soft:
                    smoother.reset()
                    vals = soft_smoother.update(vals, off)
                    off = soft_smoother.off
                    # Every step counts here: coarser ones would show up as little jumps
                    eps = (min(hue_eps, RAMP_HUE_EPS), min(sv_eps, RAMP_SV_EPS))
                elif tau <= 0.0:
                    smoother.reset()
                    vals = vals.astype(np.float64)
                else:
                    # Runs at this device's send rate, before the skip filter
                    smoother.tau = tau * HW_TAU_SCALE if is_strip and hw_transition else tau
                    vals = smoother.update(vals, off, jump=jump, cut=new_cut, force=held)
                    off = smoother.off
                    if smoother.ramping:
                        # Mid-ramp: send the intermediate steps instead of quantizing them
                        eps = (min(hue_eps, RAMP_HUE_EPS), min(sv_eps, RAMP_SV_EPS))
                screen_mode = not (music or festive)
                if screen_mode and self.dark_boost > 0:
                    vals[:, 2] = boost_dark(vals[:, 2], self.dark_boost)
                if is_strip:
                    vals[:, 2] = apply_gamma(vals[:, 2], gamma)
                if screen_mode and self.min_brightness > 0:
                    lit = ~np.asarray(off, dtype=bool)
                    vals[lit, 2] = lift_floor(vals[lit, 2], self.min_brightness)
                vals[:, 0] = np.rint(vals[:, 0]) % 360.0
                vals[:, 1:3] = np.clip(np.rint(vals[:, 1:3]), 1.0, 100.0)
                vec = (vals.astype(np.float32), off)
                if screen_mode and urgent_since is None and (
                        new_cut or held is not None
                        or (jump is not None and int(np.count_nonzero(jump)) >= URGENT_JUMP_ROWS)):
                    urgent_since = colors.captured_at
                since_last = perf() - last_sent_at
                keepalive_due = since_last >= keep_s
                send, urgent = send_decision(profile if screen_mode else None, last_sent, vec, eps,
                                             urgent_since is not None, since_last)
                if urgent and urgent_since is None:
                    urgent_since = colors.captured_at
                if not keepalive_due and not send:
                    if urgent:
                        urgent_since = None        # nothing to show after all
                    held_back = profile is not None and payload_changed(
                        last_sent, vec, RAMP_HUE_EPS, RAMP_SV_EPS)
                    if is_new:
                        stats.add_skip()
                    continue
                held_back = False

                # Smoothing "Off" means no fading at all, not even by the strip
                if music or festive:
                    transition = 0
                elif soft:
                    transition = transition_ms
                else:
                    transition = 0 if cut_pending or tau <= 0.0 else transition_ms
                make_request = build_payload(entry, idx, *vec, transition)
                t0 = perf()
                age_ms = (t0 - colors.captured_at) * 1000.0
                if urgent_since is not None:
                    stats.add_urgent_wait((t0 - urgent_since) * 1000.0)
                    urgent_since = None
                try:
                    await make_request()
                    stats.add_send(ip, (perf() - t0) * 1000.0, age_ms)
                    send_s = 0.8 * send_s + 0.2 * min(perf() - t0, 1.0)
                    entry["failures"] = 0
                    cut_pending = False
                    last_sent = vec
                    last_sent_at = last_ok[idx] = perf()
                    sent_ver, sent_cuts, sent_rows = seen, cuts, screen_rows
                    frame_rows = {v: r for v, r in frame_rows.items() if v > sent_ver}
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    stats.add_send(ip, (perf() - t0) * 1000.0, age_ms, error=True)
                    last_sent = None
                    entry["failures"] += 1
                    # First failure retries on the next frame, then every DEVICE_RETRY_S
                    retry_at = perf() + (DEVICE_RETRY_S if entry["failures"] > 1 else 0.0)
                    if entry["failures"] == 1:
                        log.warning("Device error (%s): %s", ip, error_text(e))
                    else:
                        log.debug("Device error (%s, failure %d): %s", ip, entry["failures"], e)
                    if is_session_error(e):
                        try:
                            await entry["dev"].refresh_session()
                        except Exception as re:
                            log.debug("Session refresh %s failed: %s", ip, re)
                            needs_reconnect = True
                    else:
                        needs_reconnect = True

        tasks = [asyncio.create_task(device_sender(i)) for i in range(len(devices))]
        if any(d.get("ip") and not d.get("mac") for d in config):
            tasks.append(asyncio.create_task(learn_macs()))
        crashed = set()

        try:
            # Supervisor: stats reporting + lost-control detection
            while not stop_event.is_set():
                await asyncio.sleep(0.1)
                now = perf()

                if all(now - t > ALL_DEVICES_LOST_S for t in last_ok):
                    msg = (
                        "TapoSync lost control of all devices.\n\n"
                        "This usually means:\n"
                        "\u2022 The Tapo mobile app took over control\n"
                        "\u2022 Devices went offline or changed Wi-Fi\n"
                        "\u2022 The network changed (VPN / router reboot)\n\n"
                        "You can reopen the control panel from the tray and start TapoSync again."
                    )
                    log.warning("Lost control of all devices (no successful send for %.0f s)", ALL_DEVICES_LOST_S)
                    self.status_message.emit(msg, True)
                    break

                for idx, entry in enumerate(devices):
                    down = now - last_ok[idx] > DEVICE_LOST_S
                    if down and not warned[idx]:
                        warned[idx] = True
                        log.warning("Device %s not responding for %.0f s; retrying", entry["ip"], DEVICE_LOST_S)
                        self.status_message.emit(f"Device {entry['ip']} not responding; retrying\u2026", False)
                    elif warned[idx] and not down:
                        warned[idx] = False
                        log.info("Device %s is responding again", entry["ip"])
                        self.status_message.emit(f"Device {entry['ip']} reconnected.", False)

                for t in tasks:
                    if t in crashed or not t.done() or t.cancelled() or t.exception() is None:
                        continue
                    crashed.add(t)
                    exc = t.exception()
                    log.error("Device task crashed: %s", exc, exc_info=(type(exc), exc, exc.__traceback__))

                line = stats.maybe_report(now)
                if line is not None:
                    if self.print_stats or debug_env:
                        log.info(line)
                    self.stats_message.emit(line)

        finally:
            stop_event.set()
            bus.close()
            await asyncio.to_thread(audio_engine.stop, 1.0)
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=2.0)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.to_thread(capture_thread.join, 2.0)
            await turn_off_devices(devices)

    def _capture_loop(self, bus, plans, stats, stop_event, monitor_index=0, boost_thread=False,
                      spread=(), column_filters=None):
        """Producer thread: capture + compute as fast as allowed, publish newest frame."""
        if boost_thread:
            WindowsTweaks.boost_current_thread()
        perf = time.perf_counter
        min_period = 1.0 / MAX_CAPTURE_FPS if MAX_CAPTURE_FPS else 0.0
        idle_sleep = max(0.001, min_period)
        cap = None               # ScreenCapture in use (created on this thread)
        cap_gen = None           # capture-preference generation cap was opened for
        last_img = None          # last frame (valid until the next grab); reused on static screens
        dxgi_ok = False          # DXGI worked in this run: a later GDI fallback is worth retrying
        dxgi_retry_at = None
        dxgi_retry_delay = DXGI_RETRY_SECONDS
        reported = None          # (backend, is_fallback) last shown in the UI
        fallback_notified = False
        sampling = None
        jumps = JumpTracker()
        version = 0
        crop_gen = None          # letterbox config generation the crop was computed for
        crop_shape = None        # frame shape the crop was computed for
        crop = letterbox.NO_CROP
        tracker = None           # LetterboxTracker while the mode is "auto"
        det_factor = 1           # area-reduction factor of the full frame for auto detection

        def announce(c):
            nonlocal reported, fallback_notified
            stats.set_backend(c.name)
            reason = getattr(c, "fallback_reason", None) if c.name == capture.CAPTURE_GDI else None
            key = (c.name, reason is not None)
            if key == reported:
                return
            reported = key
            if c.name == capture.CAPTURE_DXGI:
                log.info("[capture] using DXGI (%s)", c.output_info)
                self.capture_message.emit("DXGI capture, HDR" if getattr(c, "hdr", False) else "DXGI capture")
            elif reason is not None:
                log.info("[capture] using GDI, DXGI failed: %s", reason)
                if not fallback_notified:  # once per run (lock screen etc. can repeat it)
                    fallback_notified = True
                    self.status_message.emit("Using GDI capture (DXGI not available)", False)
                self.capture_message.emit("GDI capture, DXGI not available")
            else:
                log.info("[capture] using GDI")
                self.capture_message.emit("GDI capture")

        def close_capture():
            nonlocal cap, last_img
            last_img = None
            if cap is not None:
                try:
                    cap.close()
                except Exception as e:
                    log.debug("Closing %s capture failed: %s", cap.name, e)
            cap = None

        while not stop_event.is_set():
            try:
                gen_c, capture_mode = self._capture_snapshot()
                if cap is not None and gen_c != cap_gen:
                    close_capture()
                    dxgi_ok = False
                if cap is None:
                    cap = capture.create_capture(capture_mode, monitor_index)
                    cap_gen = gen_c
                    dxgi_retry_at = None
                    if cap.name == capture.CAPTURE_DXGI:
                        dxgi_ok = True
                        dxgi_retry_delay = DXGI_RETRY_SECONDS
                    elif capture_mode != capture.CAPTURE_GDI and (dxgi_ok or cap.retry_dxgi):
                        dxgi_retry_at = perf() + dxgi_retry_delay
                    announce(cap)
                elif dxgi_retry_at is not None and perf() >= dxgi_retry_at:
                    # On GDI after a transient DXGI failure (secure desktop, static screen...)
                    candidate = capture.DxgiCapture(first_frame_timeout=0.5)
                    try:
                        candidate.open(monitor_index)
                    except Exception:
                        candidate.close()
                        dxgi_retry_delay = min(dxgi_retry_delay * 2, DXGI_RETRY_MAX_SECONDS)
                        dxgi_retry_at = perf() + dxgi_retry_delay
                    else:
                        close_capture()
                        cap = candidate
                        dxgi_ok = True
                        dxgi_retry_at = None
                        dxgi_retry_delay = DXGI_RETRY_SECONDS
                        announce(cap)

                t_loop = perf()
                # RGB (H, W, 3) uint8. DXGI blocks until the desktop changes: the frame is
                # taken as soon as it exists instead of at the next poll.
                img = cap.grab(DXGI_WAIT_MS)
                t_cap = perf()
                waited = getattr(cap, "last_wait_s", 0.0)
                if img is None:
                    # Static screen: nothing to recompute, unless the black-bar config changed
                    if last_img is None or self._letterbox_snapshot()[0] == crop_gen:
                        stats.add_idle()
                        # Pointer-only updates return at once: don't spin on mouse moves
                        pause = IDLE_PAUSE_S if cap.name == capture.CAPTURE_DXGI else idle_sleep
                        stop_event.wait(pause)
                        continue
                    img = last_img
                last_img = img

                img_h, img_w = img.shape[:2]
                gen, lb_cfg = self._letterbox_snapshot()
                crop_changed = False
                if gen != crop_gen or img.shape != crop_shape:
                    if lb_cfg["mode"] == letterbox.MODE_AUTO:
                        tracker = letterbox.LetterboxTracker(img_w, img_h)
                        det_factor = reduction_factor(img_h, img_w)
                        fracs = tracker.crop_frac
                    else:
                        tracker = None
                        # Presets resolve against the real captured resolution
                        fracs = letterbox.resolve_fracs(lb_cfg, img_w, img_h)
                    crop = letterbox.crop_px(fracs, img_w, img_h)
                    crop_gen, crop_shape = gen, img.shape
                    crop_changed = True
                if tracker is not None and tracker.due(t_cap):
                    # Detection always looks at the full (uncropped) frame, every ~250 ms
                    small = downsample_area(img, det_factor)
                    cell = det_factor * det_factor
                    coverage = (small.shape[0] * cell / img_h, small.shape[1] * cell / img_w)
                    if tracker.update(small, t_cap, coverage):
                        new_crop = letterbox.crop_px(tracker.crop_frac, img_w, img_h)
                        crop_changed = crop_changed or new_crop != crop
                        crop = new_crop
                if crop_changed:
                    applied = letterbox.crop_fracs(crop, img_w, img_h)
                    self._set_applied_fracs(applied)
                    self.crop_message.emit(letterbox.describe(applied, lb_cfg["mode"], (img_w, img_h)))
                if crop != letterbox.NO_CROP:
                    t, b, l, r = crop
                    img = img[t:img_h - b, l:img_w - r]
                if sampling is None or not sampling.matches(img.shape):
                    sampling = SamplingPlan(img.shape, plans, spread=spread, **(column_filters or {}))
                sampling.vivid = self.color_weighting == COLOR_VIVID
                version += 1
                colors = jumps.update(sampling.compute(img, version, t_cap))
                t_comp = perf()

                dropped_prev = bus.publish(colors)
                stats.add_frame(
                    (t_cap - t_loop - waited) * 1000.0,   # without the wait for a new frame
                    (t_comp - t_cap) * 1000.0,
                    (t_comp - t_loop - waited) * 1000.0,
                    dropped_prev,
                )

                remaining = min_period - (perf() - t_loop)
                if remaining > 0:
                    stop_event.wait(remaining)
            except Exception as e:
                # Resolution change, locked screen, monitor unplugged...: reopen and retry
                log.warning("Capture error (%s), retrying: %s", cap.name if cap is not None else "open", e)
                close_capture()
                stop_event.wait(0.5)
        self._set_applied_fracs(None)
        close_capture()
        self.capture_message.emit("")

    def _worker(self, config, stop_event, monitor_index=0, previous=None):
        if previous is not None:
            # Let the previous run finish turning devices off before taking them over
            previous.join(PREVIOUS_RUN_WAIT_S)
            if previous.is_alive():
                log.warning("Previous TapoSync run still shutting down; starting anyway")
        tweaks = WindowsTweaks.from_tuning(load_tuning())
        try:
            if not stop_event.is_set():
                tweaks.apply()
                asyncio.run(self._run(config, stop_event, monitor_index))
        finally:
            tweaks.restore()
            if self.thread is threading.current_thread():  # a newer run owns the UI state otherwise
                self.stopped.emit()


# -----------------------------
# Main GUI Window
# -----------------------------

class MainWindow(QWidget):
    letterbox_changed = pyqtSignal()  # black-bar config changed (keeps tray menu in sync)

    def __init__(self, controller: AmbilightController, app_icon: QIcon | None):
        super().__init__()
        self.controller = controller
        self.app_icon = app_icon
        self._monitor_sizes = []
        self._running = False
        self.letterbox_cfg = load_letterbox()
        self.controller.set_letterbox(self.letterbox_cfg)

        self.setObjectName("RootPanel")
        self.setWindowTitle("TapoSync")
        self.setMinimumSize(520, 480)

        if self.app_icon is not None:
            self.setWindowIcon(self.app_icon)

        self.apply_glass()
        # Apply optional Windows blur after the window is created
        QTimer.singleShot(0, self.enable_blur)

        # Layout directly on the window (no inner card widgets)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel("TapoSync")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        layout.addWidget(title)

        subtitle = QLabel(
            "Turn your Tapo bulbs and light strips into live ambient lighting\n"
            "that follows your screen in real time."
        )
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setStyleSheet("opacity: 0.85;")
        layout.addWidget(subtitle)

        # Monitor selector
        monitor_row = QHBoxLayout()
        monitor_label = QLabel("Display:")
        monitor_label.setStyleSheet("font-weight: bold;")
        self.monitor_box = QComboBox()
        self._populate_monitors()
        monitor_row.addWidget(monitor_label)
        monitor_row.addWidget(self.monitor_box, 1)

        bars_label = QLabel("Black bars:")
        bars_label.setStyleSheet("font-weight: bold;")
        self.letterbox_box = QComboBox()
        self.letterbox_box.addItems([label for label, _ in LETTERBOX_OPTIONS])
        self.letterbox_box.setToolTip(
            "Crop letterbox/pillarbox black bars so the lights follow the real picture edges"
        )
        self._sync_letterbox_combo()
        self.letterbox_box.activated.connect(self._on_letterbox_activated)
        monitor_row.addWidget(bars_label)
        monitor_row.addWidget(self.letterbox_box)
        layout.addLayout(monitor_row)

        # Image mode selector
        mode_row = QHBoxLayout()
        mode_label = QLabel("Modo:")
        mode_label.setStyleSheet("font-weight: bold;")
        self.mode_box = QComboBox()
        self.mode_box.addItems([label for label, _ in MODE_OPTIONS])
        self.mode_box.setToolTip(
            "Películas y videos musicales: los cortes y los movimientos se siguen al instante.\n"
            "Música: la tira sigue el sonido que se está reproduciendo en la PC (no usa el micrófono).\n"
            "Navidad: luces de árbol y escenas navideñas (elegí la escena en «Efecto»).\n"
            "Imágenes suaves: todo cambia despacio, los colores se mezclan y se difuminan."
        )
        self.mode_box.setCurrentIndex(MODE_KEYS.index(self.controller.mode))
        self.mode_box.activated.connect(self._on_mode_activated)
        mode_row.addWidget(mode_label)
        mode_row.addWidget(self.mode_box, 1)
        layout.addLayout(mode_row)

        # Music mode: effect + palette
        music_row = QHBoxLayout()
        effect_label = QLabel("Efecto:")
        effect_label.setStyleSheet("font-weight: bold;")
        self.effect_box = QComboBox()
        self._music_tooltip = (
            "Ecualizador: una barra por frecuencia, graves en el centro y agudos en las puntas.\n"
            "Vúmetro: el volumen crece desde el centro y el pico cae con gravedad.\n"
            "Energía: graves, medios y agudos se abren desde el centro con sus colores.\n"
            "Ondas: el color de la música viaja desde el centro hacia las puntas.\n"
            "Ondas de golpe: cada bombo o aplauso fuerte lanza una onda del centro a las puntas.\n"
            "Pulso: toda la tira destella en cada golpe y cambia de color.\n"
            "Pantalla al ritmo: los colores de la pantalla, latiendo con la música."
        )
        self._xmas_tooltip = (
            "Árbol clásico: bombillas grandes de colores, cada una con su brillo cálido.\n"
            "Luces de hada: blanco cálido que titila al azar, como una guirnalda de hadas.\n"
            "Destellos rojo y blanco sobre un fondo verde acebo.\n"
            "Bastón de caramelo: franjas rojas y blancas que se deslizan.\n"
            "Guirnalda: rojo, blanco y verde que avanzan en cadena.\n"
            "Nieve: noche azul con copos que brillan y se derriten.\n"
            "Chimenea: brasas naranjas que crepitan.\n"
            "Show navideño: todas las escenas, una tras otra."
        )
        self._effect_list_mode = None
        self._fill_effect_box()
        self.effect_box.activated.connect(self._on_effect_activated)
        palette_label = QLabel("Paleta:")
        palette_label.setStyleSheet("font-weight: bold;")
        self.palette_box = QComboBox()
        self.palette_box.addItems([label for label, _ in PALETTES])
        self.palette_box.setToolTip("Colores del efecto. «Colores de la pantalla» toma los de la imagen.")
        self.palette_box.setCurrentIndex(PALETTE_KEYS.index(self.controller.music_palette))
        self.palette_box.activated.connect(self._on_palette_activated)
        music_row.addWidget(effect_label)
        music_row.addWidget(self.effect_box, 1)
        music_row.addWidget(palette_label)
        music_row.addWidget(self.palette_box)
        layout.addLayout(music_row)

        # Capture backend selector
        capture_row = QHBoxLayout()
        capture_label = QLabel("Capture:")
        capture_label.setStyleSheet("font-weight: bold;")
        self.capture_box = QComboBox()
        for label, _ in CAPTURE_OPTIONS:
            self.capture_box.addItem(label)
        tooltip = (
            "Auto: use DXGI and fall back to GDI if it is not available.\n"
            "DXGI (GPU): faster, low CPU, and also captures fullscreen games.\n"
            "GDI: compatible mode (slower; exclusive fullscreen games may look black)."
        )
        if not capture.dxgi_installed():
            # bettercam/dxcam missing: only GDI capture is possible
            self.capture_box.model().item(CAPTURE_MODES.index(capture.CAPTURE_DXGI)).setEnabled(False)
            tooltip += "\n\nDXGI is disabled: the bettercam package is not installed."
        self.capture_box.setToolTip(tooltip)
        self._capture_mode = load_capture()
        self.capture_box.setCurrentIndex(CAPTURE_MODES.index(self._capture_mode))
        self.controller.set_capture(self._capture_mode)
        self.capture_box.activated.connect(self._on_capture_activated)
        capture_row.addWidget(capture_label)
        capture_row.addWidget(self.capture_box, 1)

        smoothing_label = QLabel("Smoothing:")
        smoothing_label.setStyleSheet("font-weight: bold;")
        self.smoothing_box = QComboBox()
        self.smoothing_box.addItems([label for label, _ in SMOOTHING_OPTIONS])
        self.smoothing_box.setToolTip(
            "Filters small color noise (flicker) without delaying big changes such as scene cuts.\n"
            "Off: send exactly what is detected. High: strongest filtering of small changes."
        )
        self.smoothing_box.setCurrentIndex(SMOOTHING_MODES.index(self.controller.smoothing))
        self.smoothing_box.activated.connect(self._on_smoothing_activated)
        capture_row.addWidget(smoothing_label)
        capture_row.addWidget(self.smoothing_box)
        layout.addLayout(capture_row)

        # Send policy + color weighting + flash hold (screen colors)
        color_row = QHBoxLayout()
        response_label = QLabel("Respuesta:")
        response_label.setStyleSheet("font-weight: bold;")
        self.response_box = QComboBox()
        self.response_box.addItems([label for label, _ in RESPONSE_OPTIONS])
        self.response_box.setToolTip(
            "La tira acepta un cambio por vez (~0,4 s cada uno): si está ocupada, un corte de\n"
            "escena espera a que termine el cambio anterior.\n"
            "Rápida: los cortes, saltos y destellos salen al instante; los cambios lentos solo\n"
            "cuando suman 10 de brillo, 18° de tono o 15 de saturación (o cada 4 s). La tira\n"
            "queda libre casi siempre: el menor retraso en los cortes; los fundidos van a pasos.\n"
            "Equilibrada: igual, pero los cambios lentos salen al sumar 6 de brillo, 10° o 10\n"
            "de saturación (o cada 2 s).\n"
            "Suave: manda cada pasito de los fundidos, como hasta la 5.6 (la tira siempre\n"
            "ocupada: los cortes esperan más).\n"
            "No cambia el «Smoothing» ni las estelas. Modos «Películas» e «Imágenes suaves»."
        )
        self.response_box.setCurrentIndex(RESPONSE_KEYS.index(self.controller.response))
        self.response_box.activated.connect(self._on_response_activated)
        color_row.addWidget(response_label)
        color_row.addWidget(self.response_box)
        color_label = QLabel("Colores:")
        color_label.setStyleSheet("font-weight: bold;")
        self.color_box = QComboBox()
        self.color_box.addItems([label for label, _ in COLOR_OPTIONS])
        self.color_box.setToolTip(
            "Natural: el color promedio de cada zona, como siempre.\n"
            "Vivos: los objetos de colores vivos pesan más que el fondo gris u oscuro,\n"
            "así un objeto chico de color se ve en la tira en vez de perderse."
        )
        self.color_box.setCurrentIndex(COLOR_KEYS.index(self.controller.color_weighting))
        self.color_box.activated.connect(self._on_color_activated)
        color_row.addWidget(color_label)
        color_row.addWidget(self.color_box, 1)
        self.hold_checkbox = QCheckBox("Retener destellos")
        self.hold_checkbox.setStyleSheet("color: #111827;")
        self.hold_checkbox.setToolTip(
            "La tira acepta ~3 cambios por segundo: un destello más corto que eso puede pasar\n"
            "entre dos envíos y no verse. Con esta opción se envía igual, una vez.\n"
            "(Modo «Películas y videos musicales».)"
        )
        self.hold_checkbox.setChecked(self.controller.hold_flashes)
        self.hold_checkbox.toggled.connect(self._on_hold_toggled)
        color_row.addWidget(self.hold_checkbox)
        layout.addLayout(color_row)
        self._sync_smoothing_enabled()

        # Brightness for dark videos (screen modes): minimum brightness + dark-scene lift
        light_row = QGridLayout()
        light_row.setHorizontalSpacing(8)
        self.min_slider, self.min_value = self._brightness_slider(
            "Brillo mínimo:", MIN_BRIGHTNESS_MAX, self.controller.min_brightness, light_row, 0,
            "Brillo más bajo de una zona encendida. 0 = como siempre.\n"
            "Subilo si en videos oscuros la tira queda muy apagada; el negro total sigue apagado.")
        self.boost_slider, self.boost_value = self._brightness_slider(
            "Realce de oscuros:", DARK_BOOST_MAX, self.controller.dark_boost, light_row, 1,
            "Aclara las partes oscuras de la imagen sin cambiar las brillantes. 0 = como siempre.")
        light_row.setColumnStretch(1, 1)
        layout.addLayout(light_row)
        self._save_light_timer = QTimer(self)
        self._save_light_timer.setSingleShot(True)
        self._save_light_timer.timeout.connect(self._save_brightness_controls)
        self._update_brightness_labels()
        self._capture_desc = ""  # backend reported by the running capture thread

        self.rows = QVBoxLayout()
        layout.addLayout(self.rows)

        config, monitor_index = load_config()
        if monitor_index < self.monitor_box.count():
            self.monitor_box.setCurrentIndex(monitor_index)
        if config:
            for d in config:
                self.add_row(d.get("ip", ""), d.get("type", "Generic"), d.get("mappings"), d.get("edge", "all"),
                             mac=d.get("mac", ""))
        else:
            self.add_row()

        buttons = QHBoxLayout()
        add_btn = QPushButton("Add Device")
        add_btn.clicked.connect(self.add_row)

        creds_btn = QPushButton("Credentials")
        creds_btn.clicked.connect(self.open_credentials)

        start_btn = QPushButton("Save && Start")
        start_btn.clicked.connect(self.save_and_start)

        quit_btn = QPushButton("Quit")
        quit_btn.clicked.connect(self.quit_app)

        buttons.addWidget(add_btn)
        buttons.addWidget(creds_btn)
        buttons.addWidget(start_btn)
        buttons.addWidget(quit_btn)

        layout.addLayout(buttons)

        # Status row
        status_row = QHBoxLayout()
        self.status_label = QLabel("Status: Ready")
        self.status_label.setStyleSheet("opacity: 0.9;")
        status_row.addWidget(self.status_label)
        status_row.addStretch()
        self.letterbox_label = QLabel("")
        self.letterbox_label.setStyleSheet("opacity: 0.9;")
        status_row.addWidget(self.letterbox_label)
        layout.addLayout(status_row)
        self._update_letterbox_label()
        self.monitor_box.currentIndexChanged.connect(self._update_letterbox_label)

        # Loop timing stats (optional)
        show_stats = load_show_stats()
        self.controller.print_stats = show_stats
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet(
            "color: #374151; font-family: Consolas, 'Courier New', monospace; font-size: 10px;"
        )
        self.stats_label.setWordWrap(True)
        self.stats_label.setVisible(show_stats)
        layout.addWidget(self.stats_label)

        self.stats_checkbox = QCheckBox("Mostrar estadísticas")
        self.stats_checkbox.setStyleSheet("color: #111827;")
        self.stats_checkbox.setChecked(show_stats)
        self.stats_checkbox.toggled.connect(self.on_show_stats_toggled)
        layout.addWidget(self.stats_checkbox)

        # Small footer for open source vibe
        footer = QLabel(f"TapoSync {APP_VERSION} • Free & open source")
        footer.setAlignment(Qt.AlignmentFlag.AlignRight)
        footer.setStyleSheet("opacity: 0.6; font-size: 10px;")
        layout.addWidget(footer)

        # Connect controller signals
        self.controller.status_message.connect(self.on_status_message)
        self.controller.device_moved.connect(self.on_device_moved)
        self.controller.started.connect(self.on_started)
        self.controller.stopped.connect(self.on_stopped)
        self.controller.stats_message.connect(self.on_stats_message)
        self.controller.crop_message.connect(self.on_crop_message)
        self.controller.capture_message.connect(self.on_capture_message)

    def apply_glass(self):
        # Transparent OS window, single glass card as the main widget
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(0, 0, 0, 0))
        self.setPalette(palette)
        self.setAutoFillBackground(False)

        # Only style the root panel, not every QWidget
        self.setStyleSheet("""
            QLabel, QCheckBox {
                background-color: transparent;
                color: #111827;
            }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                background-color: rgb(255, 255, 255);
                border: 1px solid rgba(55, 65, 110, 120);
                padding: 6px;
                border-radius: 8px;
                color: #111827;
            }
            QComboBox QAbstractItemView {
                background-color: white;
                color: #111827;
                selection-background-color: #2563eb;
                selection-color: white;
            }
            QComboBox:disabled {
                color: rgba(17, 24, 39, 100);
                background-color: rgba(229, 231, 240, 200);
            }
            QPushButton {
                background-color: #2563eb;
                padding: 8px 14px;
                border-radius: 8px;
                color: white;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1d4ed8;
            }
            QSlider::groove:horizontal {
                height: 6px;
                border-radius: 3px;
                background: rgba(55, 65, 110, 70);
            }
            QSlider::sub-page:horizontal {
                border-radius: 3px;
                background: #2563eb;
            }
            QSlider::handle:horizontal {
                width: 16px;
                margin: -6px 0;
                border-radius: 8px;
                background: white;
                border: 2px solid #2563eb;
            }
            QSlider::sub-page:horizontal:disabled {
                background: rgba(55, 65, 110, 90);
            }
            QSlider::handle:horizontal:disabled {
                border: 2px solid rgba(55, 65, 110, 110);
            }
            QMenu {
                background-color: white;
                color: #111827;
                border: 1px solid rgba(55, 65, 110, 120);
            }
            QMenu::item:selected {
                background-color: #2563eb;
                color: white;
            }
        """)

    def paintEvent(self, event):
        # Light, nearly opaque panel: dark text stays readable over any wallpaper
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(55, 65, 110, 90), 1))
        painter.setBrush(QBrush(QColor(246, 247, 251, 238)))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        painter.end()

    def enable_blur(self):
        """Optional: enable Windows blur / acrylic behind the window (best on Win10/11)."""
        try:
            hwnd = int(self.winId())

            class ACCENTPOLICY(ctypes.Structure):
                _fields_ = [
                    ("AccentState", ctypes.c_int),
                    ("AccentFlags", ctypes.c_int),
                    ("GradientColor", ctypes.c_int),
                    ("AnimationId", ctypes.c_int)
                ]

            class WINCOMPATTRDATA(ctypes.Structure):
                _fields_ = [
                    ("Attribute", ctypes.c_int),
                    ("Data", ctypes.POINTER(ACCENTPOLICY)),
                    ("SizeOfData", ctypes.c_size_t)
                ]

            accent = ACCENTPOLICY()
            accent.AccentState = 3  # ACCENT_ENABLE_BLURBEHIND

            data = WINCOMPATTRDATA()
            data.Attribute = 19  # WCA_ACCENT_POLICY
            data.Data = ctypes.pointer(accent)
            data.SizeOfData = ctypes.sizeof(accent)

            ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
        except Exception as e:
            log.warning("Blur not applied: %s", e)

    def _populate_monitors(self):
        self.monitor_box.clear()
        with getattr(mss, "MSS", mss.mss)() as sct:  # mss >= 10 deprecates mss.mss
            # sct.monitors[0] is the virtual screen (all combined)
            # sct.monitors[1..n] are the individual physical monitors
            for i, m in enumerate(sct.monitors[1:], start=1):
                self._monitor_sizes.append((m["width"], m["height"]))
                self.monitor_box.addItem(
                    f"Display {i}  ({m['width']}x{m['height']})"
                )

    # Black bars (letterbox / pillarbox)

    def _current_monitor_size(self):
        idx = self.monitor_box.currentIndex()
        if 0 <= idx < len(self._monitor_sizes):
            return self._monitor_sizes[idx]
        return 1920, 1080

    def current_letterbox_fracs(self):
        """Effective bar fractions on the selected display (after the safety clamp).
        In auto mode this is the crop currently detected by the running capture thread."""
        if self.letterbox_cfg["mode"] == letterbox.MODE_AUTO:
            applied = self.controller.applied_letterbox_fracs()
            return applied if applied is not None else (0.0, 0.0, 0.0, 0.0)
        w, h = self._current_monitor_size()
        crop = letterbox.crop_px(letterbox.resolve_fracs(self.letterbox_cfg, w, h), w, h)
        return letterbox.crop_fracs(crop, w, h)

    def _sync_letterbox_combo(self):
        mode = self.letterbox_cfg["mode"]
        idx = LETTERBOX_MODES.index(mode) if mode in LETTERBOX_MODES else 0
        self.letterbox_box.blockSignals(True)
        self.letterbox_box.setCurrentIndex(idx)
        self.letterbox_box.blockSignals(False)

    def _update_letterbox_label(self, *_):
        # While running, the capture thread reports the crop actually applied (on_crop_message)
        if self._running:
            return
        self.letterbox_label.setText(
            letterbox.describe(self.current_letterbox_fracs(), self.letterbox_cfg["mode"], detecting=False)
        )

    def _on_letterbox_activated(self, index):
        self.choose_letterbox_mode(LETTERBOX_MODES[index])

    def choose_letterbox_mode(self, mode):
        """Select a black-bar mode (combo or tray). "custom" opens the editor dialog."""
        cfg = dict(self.letterbox_cfg)
        if mode == letterbox.MODE_CUSTOM:
            dlg = LetterboxDialog(self.current_letterbox_fracs(), self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self._sync_letterbox_combo()
                self.letterbox_changed.emit()  # revert tray check marks too
                return
            cfg = dlg.get_config()
        else:
            cfg["mode"] = mode
        self._apply_letterbox(cfg)

    def _apply_letterbox(self, cfg):
        self.letterbox_cfg = letterbox.normalize_config(cfg)
        self.controller.set_letterbox(self.letterbox_cfg)
        try:
            save_letterbox(self.letterbox_cfg)
        except Exception as e:
            log.warning("Could not save letterbox: %s", e)
        self._sync_letterbox_combo()
        self._update_letterbox_label()
        self.letterbox_changed.emit()

    def _on_capture_activated(self, index):
        mode = CAPTURE_MODES[index]
        self._capture_mode = mode
        self.controller.set_capture(mode)
        try:
            save_capture(mode)
        except Exception as e:
            log.warning("Could not save capture mode: %s", e)

    def _fill_effect_box(self):
        """Music effects or Christmas scenes, depending on the mode."""
        festive = self.controller.mode == MODE_XMAS
        if self._effect_list_mode == festive:
            return
        self._effect_list_mode = festive
        self.effect_box.clear()
        if festive:
            self.effect_box.addItems([label for label, _ in SCENES])
            self.effect_box.setCurrentIndex(SCENE_KEYS.index(self.controller.xmas_scene))
            self.effect_box.setToolTip(self._xmas_tooltip)
        else:
            self.effect_box.addItems([label for label, _ in EFFECTS])
            self.effect_box.setCurrentIndex(EFFECT_KEYS.index(self.controller.music_effect))
            self.effect_box.setToolTip(self._music_tooltip)

    def _sync_smoothing_enabled(self):
        """Soft, music and Christmas modes have their own motion; effects/scenes and
        palettes only apply where they are used."""
        mode = self.controller.mode
        self.smoothing_box.setEnabled(mode == MODE_VIDEO)
        self._fill_effect_box()
        self.effect_box.setEnabled(mode in (MODE_MUSIC, MODE_XMAS))
        self.palette_box.setEnabled(mode == MODE_MUSIC)
        self.color_box.setEnabled(mode != MODE_XMAS)
        self.response_box.setEnabled(mode in (MODE_VIDEO, MODE_SOFT))
        self.hold_checkbox.setEnabled(mode == MODE_VIDEO)

    def _on_effect_activated(self, index):
        if self.controller.mode == MODE_XMAS:
            key, value = "xmas_scene", SCENE_KEYS[index]
            self.controller.set_xmas_scene(value)
        else:
            key, value = "music_effect", EFFECT_KEYS[index]
            self.controller.set_music_effect(value)
        try:
            save_tuning_key(key, value)
        except Exception as e:
            log.warning("Could not save %s: %s", key, e)

    def _on_palette_activated(self, index):
        palette = PALETTE_KEYS[index]
        self.controller.set_music_palette(palette)
        try:
            save_tuning_key("music_palette", palette)
        except Exception as e:
            log.warning("Could not save music palette: %s", e)

    def _on_mode_activated(self, index):
        mode = MODE_KEYS[index]
        self.controller.set_mode(mode)
        self._sync_smoothing_enabled()
        self._update_brightness_labels()
        try:
            save_mode(mode)
        except Exception as e:
            log.warning("Could not save mode: %s", e)

    def _brightness_slider(self, text, maximum, value, grid, row, tooltip):
        label = QLabel(text)
        label.setStyleSheet("font-weight: bold;")
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, int(maximum))
        slider.setSingleStep(1)
        slider.setPageStep(5)
        slider.setValue(round(value))
        slider.setToolTip(tooltip)
        label.setToolTip(tooltip)
        shown = QLabel()
        shown.setMinimumWidth(40)
        shown.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        slider.valueChanged.connect(self._on_brightness_changed)
        grid.addWidget(label, row, 0)
        grid.addWidget(slider, row, 1)
        grid.addWidget(shown, row, 2)
        return slider, shown

    def _update_brightness_labels(self):
        self.min_value.setText(f"{self.min_slider.value()} %")
        self.boost_value.setText(f"{self.boost_slider.value()}")
        # They act on the screen colors: no effect in the music and Christmas modes
        screen = self.controller.mode in (MODE_VIDEO, MODE_SOFT)
        for w in (self.min_slider, self.boost_slider):
            w.setEnabled(screen)

    def _on_brightness_changed(self, _value):
        # Applied at once (the senders read it every frame), saved shortly after dragging stops
        self.controller.set_brightness_controls(self.min_slider.value(), self.boost_slider.value())
        self._update_brightness_labels()
        self._save_light_timer.start(400)

    def _save_brightness_controls(self):
        try:
            save_tuning_key("min_brightness", float(self.min_slider.value()))
            save_tuning_key("dark_boost", float(self.boost_slider.value()))
        except Exception as e:
            log.warning("Could not save brightness controls: %s", e)

    def _on_response_activated(self, index):
        response = RESPONSE_KEYS[index]
        self.controller.set_response(response)
        try:
            save_tuning_key("response", response)
        except Exception as e:
            log.warning("Could not save response: %s", e)

    def _on_color_activated(self, index):
        weighting = COLOR_KEYS[index]
        self.controller.set_color_weighting(weighting)
        try:
            save_tuning_key("color_weighting", weighting)
        except Exception as e:
            log.warning("Could not save color weighting: %s", e)

    def _on_hold_toggled(self, checked):
        self.controller.set_hold_flashes(checked)
        try:
            save_tuning_key("hold_flashes", bool(checked))
        except Exception as e:
            log.warning("Could not save hold_flashes: %s", e)

    def _on_smoothing_activated(self, index):
        level = SMOOTHING_MODES[index]
        self.controller.set_smoothing(level)
        try:
            save_smoothing(level)
        except Exception as e:
            log.warning("Could not save smoothing: %s", e)

    def add_row(self, ip="", type_name="Generic", mappings=None, edge="all", mac=""):
        row = DeviceRow(ip, type_name, mappings, edge, mac=mac)
        row.delete_btn.clicked.connect(lambda _, r=row: self.remove_row(r))
        self.rows.addWidget(row)

    def remove_row(self, row):
        row.setParent(None)

    def open_credentials(self):
        dlg = CredentialsDialog(self)
        dlg.exec()

    def save_and_start(self):
        if not ensure_credentials(self):
            QMessageBox.warning(self, "Credentials required", "Please configure Tapo credentials first.")
            return

        data = []
        for i in range(self.rows.count()):
            widget = self.rows.itemAt(i).widget()
            if isinstance(widget, DeviceRow):
                d = widget.get_data()
                if d["ip"]:
                    data.append(d)
        # Keep MACs learned while running (the rows only know the ones picked with Find)
        known = {d["ip"]: d["mac"] for d in load_config()[0] if d.get("mac")}
        for d in data:
            if not d.get("mac") and known.get(d["ip"]):
                d["mac"] = known[d["ip"]]

        monitor_index = self.monitor_box.currentIndex()
        save_config(data, monitor_index, self.stats_checkbox.isChecked(), self.letterbox_cfg, self._capture_mode)
        self.controller.start(data, monitor_index)

    def quit_app(self):
        quit_after_shutdown(self.controller)

    def closeEvent(self, event):
        event.ignore()
        self.hide()

    # Controller signal handlers

    def on_device_moved(self, mac, ip):
        for i in range(self.rows.count()):
            widget = self.rows.itemAt(i).widget()
            if isinstance(widget, DeviceRow) and widget.mac == mac:
                widget.set_found_address(ip)

    def on_status_message(self, msg: str, is_error: bool):
        if is_error:
            self.status_label.setText("Status: Error")
        else:
            # For non-error messages we keep it short; detailed text shows in popups
            self.status_label.setText("Status: " + msg.split("\n")[0])
        if is_error:
            QMessageBox.warning(self, "TapoSync", msg)

    def _running_status(self):
        if self._capture_desc:
            return f"Status: Running ({self._capture_desc})"
        return "Status: Running"

    def on_started(self):
        self._running = True
        self._capture_desc = ""
        self.status_label.setText(self._running_status())

    def on_stopped(self):
        self._running = False
        self._capture_desc = ""
        if self.status_label.text().startswith("Status: Running"):
            self.status_label.setText("Status: Stopped")
        self.stats_label.setText("")
        self._update_letterbox_label()

    def on_capture_message(self, desc: str):
        self._capture_desc = desc
        if self._running and desc:
            self.status_label.setText(self._running_status())

    def on_crop_message(self, text: str):
        if self._running:
            self.letterbox_label.setText(text)

    def on_stats_message(self, line: str):
        if self.stats_checkbox.isChecked():
            self.stats_label.setText(line)

    def on_show_stats_toggled(self, checked: bool):
        self.stats_label.setVisible(checked)
        self.controller.print_stats = checked
        try:
            save_show_stats(checked)
        except Exception as e:
            log.warning("Could not save show_stats: %s", e)


# -----------------------------
# System Tray Icon
# -----------------------------

class TrayIcon(QSystemTrayIcon):
    def __init__(self, controller: AmbilightController, window: MainWindow, app_icon: QIcon | None):
        if app_icon is not None:
            super().__init__(app_icon)
        else:
            icon = window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            super().__init__(icon)

        self.controller = controller
        self.window = window

        menu = QMenu()

        menu.addAction("Open Control Panel", self.open_window)
        menu.addAction("Configure Credentials", self.open_credentials)
        menu.addAction("Start TapoSync", self.start_taposync)
        menu.addAction("Stop TapoSync", self.stop_taposync)
        menu.addSeparator()

        bars_menu = menu.addMenu("Black bars")
        self._letterbox_group = QActionGroup(bars_menu)
        self._letterbox_group.setExclusive(True)
        self._letterbox_actions = {}
        for label, mode in LETTERBOX_OPTIONS:
            action = bars_menu.addAction(label)
            action.setCheckable(True)
            self._letterbox_group.addAction(action)
            action.triggered.connect(lambda _, m=mode: self.window.choose_letterbox_mode(m))
            self._letterbox_actions[mode] = action
        self.window.letterbox_changed.connect(self._sync_letterbox_actions)
        self._sync_letterbox_actions()

        menu.addSeparator()
        menu.addAction("Quit", self.quit_app)

        self._menu = menu  # keep the menu (and its submenu) alive
        self.setContextMenu(menu)
        self.setToolTip("TapoSync")

        self.activated.connect(self.on_activated)

        # Listen to controller for notifications
        self.controller.status_message.connect(self.on_status_message)

        self.show()

    def _sync_letterbox_actions(self):
        action = self._letterbox_actions.get(self.window.letterbox_cfg["mode"])
        if action is not None:
            action.setChecked(True)

    def open_window(self):
        self.window.showNormal()
        self.window.activateWindow()

    def open_credentials(self):
        dlg = CredentialsDialog(self.window)
        dlg.exec()

    def start_taposync(self):
        if not ensure_credentials(self.window):
            QMessageBox.warning(self.window, "Credentials required", "Please configure Tapo credentials first.")
            return

        config, monitor_index = load_config()
        if not config:
            QMessageBox.information(self.window, "No devices", "No devices configured. Open the control panel first.")
            self.open_window()
            return

        self.controller.start(config, monitor_index)

    def stop_taposync(self):
        self.controller.stop()

    def quit_app(self):
        quit_after_shutdown(self.controller)

    def on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_window()

    def on_status_message(self, msg: str, is_error: bool):
        icon = QSystemTrayIcon.MessageIcon.Critical if is_error else QSystemTrayIcon.MessageIcon.Information
        self.showMessage("TapoSync", msg, icon, 5000)


QUIT_MAX_WAIT_S = 6.0  # extra time Quit gives the worker to turn devices off


def quit_after_shutdown(controller):
    """Stop the controller and quit once its worker is done (bounded), without freezing the GUI."""
    controller.stop(join=True)
    deadline = time.monotonic() + QUIT_MAX_WAIT_S

    def check():
        if controller.is_busy() and time.monotonic() < deadline:
            QTimer.singleShot(100, check)
        else:
            QApplication.quit()

    check()


# -----------------------------
# Entry + Icon Loader
# -----------------------------

def _asset_base():
    """Return the base directory for bundled assets (handles PyInstaller frozen exe)."""
    if getattr(sys, "frozen", False):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def load_app_icon():
    """
    Load assets/icon.ico relative to this file, if it exists.
    Returns QIcon or None.
    """
    try:
        icon_path = os.path.join(_asset_base(), "assets", "icon.ico")
        if os.path.exists(icon_path):
            return QIcon(icon_path)
    except Exception as e:
        log.debug("App icon not loaded: %s", e)
    return None


if __name__ == "__main__":
    setup_logging()
    app = QApplication(sys.argv)

    app_icon = load_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)

    controller = AmbilightController()
    window = MainWindow(controller, app_icon)
    tray = TrayIcon(controller, window, app_icon)

    window.show()
    sys.exit(app.exec())
