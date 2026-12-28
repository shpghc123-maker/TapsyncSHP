"""
The sync engine: screen capture loop, color pipeline driver and device senders
(AmbilightController), with no widgets.
"""

import asyncio
import collections
import ctypes
import dataclasses
import statistics
import sys
import threading
import time

import numpy as np
from PyQt6.QtCore import QObject, pyqtSignal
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
import lights
from audio import AudioEngine
from color import (
    COLOR_VIVID,
    COLUMN_EDGES,
    DARK_BOOST_MAX,
    FLASH_WINDOW_S,
    MAX_BRIGHTNESS_MIN,
    MIN_BRIGHTNESS_MAX,
    MODE_MUSIC,
    MODE_SOFT,
    MODE_VIDEO,
    MODE_XMAS,
    OFF_STATE,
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
    factor_for_scaled,
    lift_floor,
    normalize_color_weighting,
    normalize_mode,
    normalize_smoothing,
    pick_flashes,
    reduction_factor,
    same_scene,
)
from music import (
    MusicVisualizer,
    normalize_effect,
    normalize_palette,
)
from settings import (
    ON_STOP_OFF,
    ON_STOP_RESTORE,
    RESPONSE_BALANCED,
    RESPONSE_FAST,
    STRIP_SEGMENTS,
    ZONE_DEVICE_TYPES,
    debug_env_enabled,
    get_credentials,
    load_capture,
    load_env_file,
    load_letterbox,
    load_show_stats,
    load_tuning,
    log,
    normalize_on_stop,
    normalize_response,
    remember_device_mac,
    update_device_address,
)
from xmas import ChristmasLights, normalize_scene

# Newer tapo releases renamed SegmentEffectType.None to NONE
SEGMENT_EFFECT_NONE = getattr(SegmentEffectType, "None", None) or SegmentEffectType.NONE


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
PATIENT_RETRY_S = 5.0        # the same while waiting for the first light (start with Windows)
SUSPEND_GAP_S = 5.0          # the supervisor (0.1 s steps) not running this long = PC suspended
XMAS_POLL_S = 0.1            # pace at which the paused capture looks for a mode change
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
HW_TAU_SCALE = 0.5     # software smoothing left when the strip fades by itself (avoids adding lags)
HEALTH_POLL_S = 60.0   # signal and overheating of each light are read this often, when it is free


async def connect_device(client, typ, ip, look=None):
    """Open the tapo handler for one configured device and switch it on (after ``look(dev)``,
    which can still see how it was)."""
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
    if look is not None:
        await look(dev)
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


def is_login_error(err):
    """True when the device answered but rejected the email / password: retrying is useless."""
    text = str(err)
    return "Unauthorized" in text or "InvalidCredentials" in text


async def release_devices(devices, on_stop=ON_STOP_OFF):
    """Switch every connected device off, or leave it as it was before the sync, concurrently;
    failures/timeouts of one don't affect the others."""
    async def release(entry):
        if on_stop == ON_STOP_RESTORE:
            try:
                await asyncio.wait_for(lights.restore(entry["dev"], entry.get("state")), DEVICE_OFF_TIMEOUT_S)
                return
            except Exception as e:
                log.warning("Could not leave %s as it was, turning it off: %s", entry["ip"], error_text(e))
        try:
            await asyncio.wait_for(entry["dev"].off(), DEVICE_OFF_TIMEOUT_S)
        except Exception as e:
            log.warning("Could not turn off %s: %s", entry["ip"], error_text(e))

    await asyncio.gather(*(release(entry) for entry in devices if entry["dev"] is not None))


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
        self._cond = threading.Condition()    # reentrant: pause() publishes
        self._version = 0
        self._data = None
        self._taken = True
        self._closed = False
        self.paused = False   # capture paused: the newest frame is not what the screen shows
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
            self.paused = False
            self._cond.notify_all()
            self._wake()
            return dropped_prev

    def pause(self, placeholder):
        """The screen is not being captured. Consumers that need a frame to work at all get
        ``placeholder()`` if there was none yet."""
        with self._cond:
            if self._data is None:
                self.publish(placeholder())
            self.paused = True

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
    health_message = pyqtSignal(str, bool)  # signal of every light, one per line; True = one overheats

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
        self.max_brightness = tuning["max_brightness"]
        self.dark_boost = tuning["dark_boost"]
        self.natural_whites = tuning["natural_whites"]
        self.on_stop = tuning["on_stop"]    # read when the sync ends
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

    def set_brightness_controls(self, min_brightness, dark_boost, max_brightness=100.0):
        self.min_brightness = min(max(float(min_brightness), 0.0), float(MIN_BRIGHTNESS_MAX))
        self.dark_boost = min(max(float(dark_boost), 0.0), float(DARK_BOOST_MAX))
        self.max_brightness = min(max(float(max_brightness), float(MAX_BRIGHTNESS_MIN)), 100.0)

    def set_natural_whites(self, enabled):
        self.natural_whites = bool(enabled)

    def set_on_stop(self, choice):
        self.on_stop = normalize_on_stop(choice)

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

    def start(self, config, monitor_index=0, patient=False):
        """``patient`` (start with Windows): if no light answers yet, wait for the first one
        as long as it takes instead of giving up with an error."""
        previous = None
        # Stop previous run if active
        if self.thread and self.thread.is_alive():
            self.stop(join=True)
            if self.thread.is_alive():
                # Still turning devices off: the new worker waits for it (off the GUI thread)
                previous = self.thread

        if not config:
            self.status_message.emit("No hay luces cargadas. Agregá al menos una.", True)
            return

        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._worker,
            args=(config, self.stop_event, monitor_index, previous, patient),
            name="TapsyncSHP-worker",
            daemon=True
        )
        self.thread.start()
        self.started.emit()
        self.status_message.emit("TapsyncSHP iniciada.", False)
        log.info("TapsyncSHP thread started")

    def stop(self, join=False):
        """Signal the worker to stop; join=True waits at most STOP_JOIN_TIMEOUT_S."""
        if self.stop_event:
            self.stop_event.set()
        if join and self.thread is not None:
            self.thread.join(STOP_JOIN_TIMEOUT_S)
            if self.thread.is_alive():
                log.info("TapsyncSHP worker still shutting down in the background")
        self.stopped.emit()
        self.status_message.emit("TapsyncSHP detenida.", False)
        log.info("TapsyncSHP stopped")

    def is_busy(self):
        """True while a worker thread (possibly still turning devices off) is alive."""
        return self.thread is not None and self.thread.is_alive()

    async def _run(self, config, stop_event, monitor_index=0, patient=False):
        # Reload env in case it changed
        load_env_file()
        email, password = get_credentials()
        if not email or not password:
            msg = "Falta tu cuenta Tapo. Abrí «Cuenta Tapo» y cargá el correo y la contraseña."
            self.status_message.emit(msg, True)
            return

        try:
            client = ApiClient(email, password)
        except Exception as e:
            msg = f"No se pudo usar tu cuenta Tapo. Revisá el correo y la contraseña en «Cuenta Tapo».\nDetalle: {e}"
            self.status_message.emit(msg, True)
            return

        devices = []        # "dev" is None while a device has not been reached yet
        rejected_ips = []   # refused the login: not retried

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
            self.status_message.emit(f"La luz ahora está en la IP {new_ip} (antes {old_ip}).", False)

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

        health_shown = None

        def note_health(entry, health):
            """Show a light's signal; tell once when it starts to overheat."""
            nonlocal health_shown
            if health is None:
                return
            name = f"{entry['type']} {entry['ip']}"
            before, entry["health"] = entry.get("health"), health
            if health.overheated and not (before and before.overheated):
                log.warning("%s reports that it is overheating", name)
                self.status_message.emit(f"La luz {name} se está sobrecalentando. Revisá que tenga ventilación "
                                         "o bajá el «Brillo máximo».", False)
            everyone = devices if any(e is entry for e in devices) else [*devices, entry]
            known = [e for e in everyone if e.get("health")]
            shown = ("\n".join(lights.describe_health(f"{e['type']} {e['ip']}", e["health"]) for e in known),
                     any(e["health"].overheated for e in known))
            if shown != health_shown:
                health_shown = shown
                self.health_message.emit(*shown)

        async def open_light(entry, ip):
            """Connect one light and leave its handler in the entry."""
            async def look(dev):
                state, health = await lights.read_info(dev)
                entry.setdefault("state", state)    # later in the run it already shows our colors
                note_health(entry, health)

            entry["dev"] = await asyncio.wait_for(
                connect_device(client, entry["type"], ip, look), DEVICE_CONNECT_TIMEOUT_S)

        async def find_and_open(entry):
            """open_light at its saved IP or, failing that, at the one its MAC has now."""
            ip, mac = entry["ip"], entry["mac"]
            try:
                if not ip:
                    raise ConnectionError("no IP saved")
                await open_light(entry, ip)
            except Exception:
                # The router may have given it a new IP: look it up by MAC
                found = (await search_network()).get(mac) if mac else None
                if not found or found.ip == ip:
                    raise
                await open_light(entry, found.ip)
                moved(mac, ip, found.ip)
                entry["ip"] = entry["config"]["ip"] = found.ip
            if entry["mappings"]:
                n_mapped = sum(m.get("end", 0) - m.get("start", 0) + 1 for m in entry["mappings"])
                log.info("Connected: %s (%s, %d mapped segments)", entry["ip"], entry["type"], n_mapped)
            else:
                log.info("Connected: %s (%s, edge=%s)", entry["ip"], entry["type"], entry["edge"])

        # Connect each configured device
        for d in config:
            if stop_event.is_set():
                break
            typ = d.get("type", "Generic")
            entry = {
                "dev": None, "type": typ, "ip": d.get("ip", ""), "mac": d.get("mac", ""), "config": d,
                "mappings": d.get("mappings", []), "total_segments": STRIP_SEGMENTS.get(typ, 0),
                "edge": d.get("edge", "all"),
            }
            if not entry["ip"] and not entry["mac"]:
                continue
            try:
                await find_and_open(entry)
            except Exception as e:
                log.warning("Failed to connect %s (%s): %s", entry["ip"], typ, error_text(e))
                if is_login_error(e):
                    rejected_ips.append(entry["ip"])
                    continue
            # Unreachable ones (off, Wi-Fi not ready yet...) stay in: their sender keeps trying
            devices.append(entry)

        async def wait_for_first_light():
            """Nobody is there yet (the PC has just started, or the lights are unplugged):
            keep trying quietly, without capturing the screen for nobody."""
            log.info("No light answers yet: waiting for the first one")
            self.status_message.emit("Esperando a que respondan las luces…", False)
            while devices and all(entry["dev"] is None for entry in devices):
                if await asyncio.to_thread(stop_event.wait, PATIENT_RETRY_S):
                    return
                for entry in list(devices):
                    try:
                        await find_and_open(entry)
                    except Exception as e:
                        log.debug("Still no answer from %s: %s", entry["ip"], error_text(e))
                        if is_login_error(e):
                            rejected_ips.append(entry["ip"])
                            devices.remove(entry)
                    if stop_event.is_set():
                        return

        if patient and devices and all(entry["dev"] is None for entry in devices) and not stop_event.is_set():
            await wait_for_first_light()

        if stop_event.is_set():
            await release_devices(devices, self.on_stop)
            return

        def none_connected(ips):
            msg = "No se conectó ninguna luz. Revisá que estén encendidas, su IP, su modelo y el Wi-Fi."
            if rejected_ips:
                msg += "\nRevisá también el correo y la contraseña en «Cuenta Tapo»: fueron rechazados."
            if ips:
                msg += "\n\nNo respondieron:\n" + "\n".join(f" - {ip}" for ip in ips)
            self.status_message.emit(msg, True)

        if not devices:
            none_connected(rejected_ips)
            return

        if rejected_ips:
            msg = (
                "Algunas luces rechazaron tu cuenta:\n"
                + "\n".join(f" - {ip}" for ip in rejected_ips)
                + "\n\nRevisá el correo y la contraseña en «Cuenta Tapo»."
            )
            self.status_message.emit(msg, True)
        missing = [entry["ip"] or entry["mac"] for entry in devices if entry["dev"] is None]
        if missing:
            self.status_message.emit(f"Todavía no responden, se sigue probando: {', '.join(missing)}", False)

        log.info("TapsyncSHP running with devices:")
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
            name="TapsyncSHP-capture",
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

        def build_payload(entry, idx, vals, off, transition=0, white=False):
            """Turn final integer rows (values Nx3, off mask N) into a device coroutine factory.

            transition: ms the strip takes to fade to these colors (only with hw_transition).
            white: show it with the white LEDs of a bulb.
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
                            name="TapsyncSHP",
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
                        effect = effect.with_id(f"{lights.EFFECT_ID_PREFIX}{idx:012x}")
                    return lambda: dev.set_lighting_effect(effect)
                effect = SegmentEffect(
                    name="TapsyncSHP",
                    type=SEGMENT_EFFECT_NONE,
                    is_custom=True,
                    enabled=True,
                    brightness=100,
                    display_colors=states[:4],
                ).with_segments(list(range(plans[idx].total_segments))).with_states(states)
                if fixed_effect_id:
                    # The default is a random id per object, i.e. a "new effect" every frame
                    effect = effect.with_id(f"{lights.EFFECT_ID_PREFIX}{idx:012x}")
                return lambda: dev.set_segment_effect(effect)
            b_hue, b_sat, b_bri = rows[0]
            if white:
                kelvin = lights.white_kelvin(b_hue, b_sat)
                return lambda: dev.set().color_temperature(kelvin).brightness(b_bri).send(dev)
            # Single combined call: hue + saturation + brightness
            return lambda: dev.set().hue_saturation(b_hue, b_sat).brightness(b_bri).send(dev)

        async def device_sender(idx):
            """Send the newest frame to one device; at most one request in flight.

            Frames that don't change the color noticeably are skipped, but the last
            payload is resent every keepalive_s to keep the session/control alive.
            """
            entry = devices[idx]
            ip = entry["ip"]
            needs_reconnect = entry["dev"] is None     # not reached at start: keep trying
            # Consecutive failed attempts; only a successful send resets it
            entry["failures"] = 1 if needs_reconnect else 0
            retry_at = perf() + DEVICE_RETRY_S if needs_reconnect else 0.0  # next attempt not before this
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
            sent_ceiling = None     # "Brillo máximo" of the last send
            has_whites = not is_strip and entry["type"] in lights.WHITE_TYPES
            whites = lights.WhiteSwitch()
            health_at = perf() + HEALTH_POLL_S      # next reading of the signal

            async def check_health():
                nonlocal health_at
                _, health = await lights.read_info(entry["dev"])
                note_health(entry, health)
                health_at = perf() + HEALTH_POLL_S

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
                if bus.paused and self.mode != MODE_XMAS:
                    continue    # just left the Christmas mode: wait for the screen as it is now
                if needs_reconnect:
                    # Full reconnect (new handshake + on), e.g. after the bulb lost power
                    try:
                        await open_light(entry, ip)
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
                floor = self.min_brightness if screen_mode else 0.0
                ceiling = self.max_brightness
                lit = ~np.asarray(off, dtype=bool)
                final = vals.copy()
                if floor > 0 or ceiling < 100:
                    final[lit, 2] = lift_floor(vals[lit, 2], floor, ceiling)
                if floor > 0:
                    vals[lit, 2] = lift_floor(vals[lit, 2], floor)
                for v in (vals, final):
                    v[:, 0] = np.rint(v[:, 0]) % 360.0
                    v[:, 1:3] = np.clip(np.rint(v[:, 1:3]), 1.0, 100.0)
                # What to send is decided without the ceiling: dimmed for the night, the lights
                # still follow the picture with the same detail
                vec = (vals.astype(np.float32), off)
                if ceiling != sent_ceiling:
                    sent_ceiling, last_sent = ceiling, None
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
                    if perf() >= health_at and not entry["failures"]:
                        await check_health()    # the light is free now
                    continue
                held_back = False

                # Smoothing "Off" means no fading at all, not even by the strip
                if music or festive:
                    transition = 0
                elif soft:
                    transition = transition_ms
                else:
                    transition = 0 if cut_pending or tau <= 0.0 else transition_ms
                white = has_whites and screen_mode and self.natural_whites and whites.update(final[0, 1])
                make_request = build_payload(entry, idx, final, off, transition, white)
                t0 = perf()
                age_ms = None if festive else (t0 - colors.captured_at) * 1000.0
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
                    if perf() >= health_at + HEALTH_POLL_S:
                        await check_health()    # never free (music, lights in motion): now or never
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
            last_tick = perf()
            while not stop_event.is_set():
                await asyncio.sleep(0.1)
                now = perf()
                gap, last_tick = now - last_tick, now
                if gap > SUSPEND_GAP_S:
                    # The clock ran on while the PC slept, but nobody could send: don't count it
                    log.info("Resuming after %.0f s suspended", gap)
                    last_ok[:] = [min(now, t + gap) for t in last_ok]

                if all(now - t > ALL_DEVICES_LOST_S for t in last_ok):
                    if all(entry["dev"] is None for entry in devices):
                        log.warning("No device answered in %.0f s", ALL_DEVICES_LOST_S)
                        none_connected([entry["ip"] or entry["mac"] for entry in devices] + rejected_ips)
                        break
                    msg = (
                        "TapsyncSHP perdió el control de todas las luces.\n\n"
                        "Suele pasar porque:\n"
                        "\u2022 La app Tapo del celular tomó el control\n"
                        "\u2022 Las luces se desconectaron o cambiaron de Wi-Fi\n"
                        "\u2022 Cambió la red (VPN o reinicio del router)\n\n"
                        "Podés volver a iniciar desde el ícono junto al reloj."
                    )
                    log.warning("Lost control of all devices (no successful send for %.0f s)", ALL_DEVICES_LOST_S)
                    self.status_message.emit(msg, True)
                    break

                for idx, entry in enumerate(devices):
                    down = now - last_ok[idx] > DEVICE_LOST_S
                    if down and not warned[idx]:
                        warned[idx] = True
                        log.warning("Device %s not responding for %.0f s; retrying", entry["ip"], DEVICE_LOST_S)
                        self.status_message.emit(f"La luz {entry['ip']} no responde; se sigue probando\u2026", False)
                    elif warned[idx] and not down:
                        warned[idx] = False
                        log.info("Device %s is responding again", entry["ip"])
                        self.status_message.emit(f"La luz {entry['ip']} volvió a responder.", False)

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
            await release_devices(devices, self.on_stop)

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
                self.capture_message.emit("captura DXGI, HDR" if getattr(c, "hdr", False) else "captura DXGI")
            elif reason is not None:
                log.info("[capture] using GDI, DXGI failed: %s", reason)
                if not fallback_notified:  # once per run (lock screen etc. can repeat it)
                    fallback_notified = True
                    self.status_message.emit("Se usa la captura GDI (DXGI no está disponible)", False)
                self.capture_message.emit("captura GDI, DXGI no disponible")
            else:
                log.info("[capture] using GDI")
                self.capture_message.emit("captura GDI")

        def close_capture():
            nonlocal cap, last_img
            last_img = None
            if cap is not None:
                try:
                    cap.close()
                except Exception as e:
                    log.debug("Closing %s capture failed: %s", cap.name, e)
            cap = None

        def blank_frame():
            shape = (90, 160, 3)
            return SamplingPlan(shape, plans).compute(np.zeros(shape, dtype=np.uint8), 0, perf())

        resuming = False         # the capture was paused: publish the picture even if it is still

        while not stop_event.is_set():
            try:
                if self.mode == MODE_XMAS:
                    # Christmas lights ignore the screen. The backend stays open, so leaving
                    # this mode does not have to wait for it.
                    if not bus.paused:
                        bus.pause(blank_frame)
                    resuming = True
                    stop_event.wait(XMAS_POLL_S)
                    continue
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
                    # or the picture was not published because the capture was paused
                    if last_img is None or (not resuming and self._letterbox_snapshot()[0] == crop_gen):
                        stats.add_idle()
                        # Pointer-only updates return at once: don't spin on mouse moves
                        pause = IDLE_PAUSE_S if cap.name == capture.CAPTURE_DXGI else idle_sleep
                        stop_event.wait(pause)
                        continue
                    img = last_img
                last_img = img
                resuming = False

                img_h, img_w = img.shape[:2]
                scale = getattr(cap, "scale", 1)    # times smaller than the screen
                gen, lb_cfg = self._letterbox_snapshot()
                crop_changed = False
                if gen != crop_gen or img.shape != crop_shape:
                    if lb_cfg["mode"] == letterbox.MODE_AUTO:
                        tracker = letterbox.LetterboxTracker(img_w, img_h)
                        det_factor = reduction_factor(img_h, img_w, factor_for_scaled(img_h, img_w, scale))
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
                        fracs = tracker.crop_frac
                        new_crop = letterbox.crop_px(fracs, img_w, img_h)
                        crop_changed = crop_changed or new_crop != crop
                        crop = new_crop
                if crop_changed:
                    # What is shown: as it is on the screen, not rounded to a shrunk picture
                    whole = cap.size() if scale > 1 else (img_w, img_h)
                    applied = letterbox.crop_fracs(letterbox.crop_px(fracs, *whole), *whole)
                    self._set_applied_fracs(applied)
                    self.crop_message.emit(letterbox.describe(applied, lb_cfg["mode"], whole))
                if crop != letterbox.NO_CROP:
                    t, b, l, r = crop
                    img = img[t:img_h - b, l:img_w - r]
                if sampling is None or not sampling.matches(img.shape):
                    sampling = SamplingPlan(img.shape, plans, spread=spread, **(column_filters or {}),
                                            downsample=factor_for_scaled(img_h, img_w, scale))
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

    def _worker(self, config, stop_event, monitor_index=0, previous=None, patient=False):
        if previous is not None:
            # Let the previous run finish turning devices off before taking them over
            previous.join(PREVIOUS_RUN_WAIT_S)
            if previous.is_alive():
                log.warning("Previous TapsyncSHP run still shutting down; starting anyway")
        tweaks = WindowsTweaks.from_tuning(load_tuning())
        try:
            if not stop_event.is_set():
                tweaks.apply()
                asyncio.run(self._run(config, stop_event, monitor_index, patient))
        finally:
            tweaks.restore()
            if self.thread is threading.current_thread():  # a newer run owns the UI state otherwise
                self.stopped.emit()
