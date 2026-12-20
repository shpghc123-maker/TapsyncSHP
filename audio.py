"""
System audio capture and music analysis for TapsyncSHP's music mode.

- ``LoopbackCapture``: whatever Windows is playing on the default output device,
  through WASAPI loopback (COM via ``comtypes``; no extra packages, no microphone).
- ``MusicAnalyzer``: FFT -> 16 log-spaced bands (40 Hz - 16 kHz, like WLED's GEQ),
  a fixed pink-noise equalization plus one automatic gain (quiet and loud songs
  both fill the range, steady hiss stays dark), a bass-onset
  beat detector and a tempo (BPM) tracker that predicts the next beats.
- ``AudioEngine``: background thread tying both together. Consumers read the
  newest ``AudioFeatures`` and the recent history (to step their animations).

Pure analysis code (``MusicAnalyzer``) has no Windows dependency, so it can be
tested with synthetic signals.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass, field

import numpy as np

log = logging.getLogger("tapsyncshp.audio")

N_BANDS = 16
FFT_SIZE = 2048
HOP_S = 0.010               # analysis step (100 Hz)
BAND_LO_HZ, BAND_HI_HZ = 40.0, 16000.0
SILENCE_RMS = 1e-4          # ~ -80 dBFS: below this there is no music
AGC_DECAY_S = 6.0           # how fast the per-band reference level forgets a loud part
NOISE_GATE = 0.12          # band levels below this share of the reference read as 0
PINK_SLOPE = 0.5            # music gets quieter with frequency (~1/f power): band weight ~ f^slope
RISE, FALL = 0.75, 0.18     # per-step smoothing of the displayed band levels (fast up, slow down)
BEAT_MIN_GAP_S = 0.24       # at most ~250 BPM
BEAT_RATIO = 1.45           # onset when bass flux exceeds this times its recent average
BPM_MIN, BPM_MAX = 60.0, 200.0
CLAP_BANDS = slice(8, 14)   # ~0.8-7.5 kHz: claps, snares, hi crashes
CLAP_RATIO = 2.0            # clap onset: high-band flux this many times its recent average ...
CLAP_MIN = 0.15             # ... and at least this share of the gain reference
CLAP_MIN_GAP_S = 0.12
HISTORY_S = 2.0


@dataclass(frozen=True)
class AudioFeatures:
    """One analysis step. Levels are 0-1 after automatic gain."""
    t: float                    # perf_counter time of the step
    bands: np.ndarray           # (N_BANDS,) smoothed band levels, bass first
    level: float                # overall loudness
    bass: float
    mid: float
    treble: float
    beat: bool                  # a beat (bass onset) was detected in this step
    beats: int                  # beats detected so far
    last_beat_t: float          # time of the last beat (0 = none yet)
    period: float               # beat period in seconds (0 = tempo unknown)
    confidence: float           # 0-1, how regular the recent beats are
    silent: bool
    hit: str = ""               # "kick" or "clap" when a strong hit starts in this step
    hits: int = 0               # hits (kicks + claps) so far
    hit_strength: float = 0.0   # 0-1, how strong this step's hit is


SILENT_FEATURES = AudioFeatures(0.0, np.zeros(N_BANDS), 0.0, 0.0, 0.0, 0.0, False, 0, 0.0, 0.0, 0.0, True)


# -----------------------------
# Analysis (pure numpy)
# -----------------------------

def band_edges(rate, n_fft=FFT_SIZE, n_bands=N_BANDS, lo=BAND_LO_HZ, hi=BAND_HI_HZ):
    """FFT bin index bounds of ``n_bands`` log-spaced bands (each at least one bin)."""
    hi = min(hi, rate / 2 * 0.95)
    freqs = np.geomspace(lo, hi, n_bands + 1)
    bins = np.round(freqs * n_fft / rate).astype(int)
    for k in range(1, len(bins)):
        bins[k] = max(bins[k], bins[k - 1] + 1)
    return bins


@dataclass
class _Tempo:
    onsets: deque = field(default_factory=lambda: deque(maxlen=12))
    period: float = 0.0
    confidence: float = 0.0

    def add(self, t):
        self.onsets.append(t)
        if len(self.onsets) < 4:
            return
        iv = np.diff(np.array(self.onsets))
        iv = iv[(iv > 60.0 / BPM_MAX * 0.9) & (iv < 60.0 / BPM_MIN * 1.1)]
        if len(iv) < 3:
            return
        # Fold double/half-time intervals onto the dominant one
        p = float(np.median(iv))
        folded = np.where(iv > 1.5 * p, iv / 2, np.where(iv < 0.67 * p, iv * 2, iv))
        p = float(np.median(folded))
        close = np.abs(folded - p) < 0.12 * p
        self.confidence = float(np.mean(close))
        if close.sum() >= 2:
            p = float(np.mean(folded[close]))
            self.period = p if self.period == 0 else 0.6 * self.period + 0.4 * p


class MusicAnalyzer:
    """Turns mono float samples into ``AudioFeatures``, one per ``HOP_S`` of audio."""

    def __init__(self, rate):
        self.rate = int(rate)
        self.hop = max(1, round(self.rate * HOP_S))
        self.window = np.hanning(FFT_SIZE).astype(np.float32)
        self.edges = band_edges(self.rate)
        self.buf = np.zeros(FFT_SIZE, dtype=np.float32)
        self.pending = np.zeros(0, dtype=np.float32)
        centers = np.sqrt(self.edges[:-1] * self.edges[1:]) * self.rate / FFT_SIZE
        self.weights = (centers / 1000.0) ** PINK_SLOPE  # fixed per-band equalization (like WLED)
        self.ref = 1e-3                        # automatic gain: one reference for all bands
        self.level_ref = 1e-3
        self.bands = np.zeros(N_BANDS)
        self.prev_bass = 0.0
        self.flux_avg = 0.0
        self.prev_hi = 0.0
        self.hi_avg = 0.0
        self.last_clap_t = 0.0
        self.hits = 0
        self.beats = 0
        self.last_beat_t = 0.0
        self.tempo = _Tempo()
        self.clock = 0.0                       # audio time of the next step (s)

    def push(self, mono, t_end=None):
        """Feed samples; returns the list of AudioFeatures produced. ``t_end`` is the
        wall time of the last sample (default: audio clock, useful for tests)."""
        data = np.concatenate([self.pending, np.asarray(mono, dtype=np.float32)])
        n_steps = len(data) // self.hop
        out = []
        for k in range(n_steps):
            chunk = data[k * self.hop:(k + 1) * self.hop]
            self.buf = np.concatenate([self.buf[len(chunk):], chunk])
            self.clock += self.hop / self.rate
            t = self.clock if t_end is None else t_end - (n_steps - 1 - k) * self.hop / self.rate
            out.append(self._step(t))
        self.pending = data[n_steps * self.hop:]
        return out

    def _step(self, t):
        dt = self.hop / self.rate
        frame = self.buf
        rms = float(np.sqrt(np.mean(frame[-self.hop * 4:] ** 2)))
        spec = np.abs(np.fft.rfft(frame * self.window))
        power = np.array([spec[a:b].mean() for a, b in zip(self.edges[:-1], self.edges[1:])])
        silent = rms < SILENCE_RMS

        # Automatic gain: references follow peaks at once, forget them over AGC_DECAY_S
        forget = np.exp(-dt / AGC_DECAY_S)
        weighted = power * self.weights
        self.ref = max(float(weighted.max()), self.ref * forget, 1e-6)
        self.level_ref = max(rms, self.level_ref * forget, 1e-4)
        gated = np.clip((weighted / self.ref - NOISE_GATE) / (1.0 - NOISE_GATE), 0, 1)
        target = np.zeros(N_BANDS) if silent else gated ** 1.5
        coef = np.where(target > self.bands, RISE, FALL)
        self.bands = self.bands + coef * (target - self.bands)
        level = 0.0 if silent else min(1.0, rms / self.level_ref)

        # Beats: positive change of bass energy against its own running average
        bass_now = float(power[:3].sum())
        flux = max(0.0, bass_now - self.prev_bass)
        self.prev_bass = bass_now
        beat = False
        if (not silent and flux > BEAT_RATIO * self.flux_avg and flux > 0.02 * self.ref / self.weights[:3].mean()
                and t - self.last_beat_t >= BEAT_MIN_GAP_S):
            beat = True
            self.beats += 1
            self.last_beat_t = t
            self.tempo.add(t)
        # Claps / snares: same idea on the upper-mid bands, a sharper and shorter onset
        hi_now = float(weighted[CLAP_BANDS].sum())
        hi_flux = max(0.0, hi_now - self.prev_hi)
        self.prev_hi = hi_now
        hit, strength = "", 0.0
        if beat:
            hit, strength = "kick", min(1.0, flux / max(4.0 * self.flux_avg, 1e-12))
        elif (not silent and hi_flux > CLAP_RATIO * self.hi_avg and hi_flux > CLAP_MIN * self.ref
              and t - self.last_clap_t >= CLAP_MIN_GAP_S and t - self.last_beat_t >= CLAP_MIN_GAP_S):
            hit, strength = "clap", min(1.0, hi_flux / max(5.0 * self.hi_avg, 1e-12))
            self.last_clap_t = t
        if hit:
            self.hits += 1
            strength = max(strength, 0.35)
        self.hi_avg = 0.93 * self.hi_avg + 0.07 * hi_flux
        self.flux_avg = 0.93 * self.flux_avg + 0.07 * flux
        if silent:
            self.tempo.confidence *= 0.98

        b = self.bands
        return AudioFeatures(
            t=t, bands=b.copy(), level=level,
            bass=float(b[:4].mean()), mid=float(b[4:10].mean()), treble=float(b[10:].mean()),
            beat=beat, beats=self.beats, last_beat_t=self.last_beat_t,
            period=self.tempo.period, confidence=self.tempo.confidence, silent=silent,
            hit=hit, hits=self.hits, hit_strength=strength,
        )


def beat_phase(features, t):
    """(phase 0-1 since the last beat, beats elapsed) at time ``t``, predicting with the
    tempo when it is reliable; phase grows past 1 when no tempo is known."""
    if features.last_beat_t <= 0:
        return 1.0, features.beats
    since = t - features.last_beat_t
    if features.period > 0 and features.confidence >= 0.5:
        n = int(since // features.period)
        return (since - n * features.period) / features.period, features.beats + n
    return since / 0.5, features.beats


# -----------------------------
# WASAPI loopback (Windows)
# -----------------------------

CLSCTX_ALL = 23
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
WAVE_FORMAT_PCM, WAVE_FORMAT_IEEE_FLOAT, WAVE_FORMAT_EXTENSIBLE = 1, 3, 0xFFFE
REFTIMES_PER_SEC = 10_000_000


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1      # mmreg.h packs it to 18 bytes; WAVEFORMATEXTENSIBLE continues right after
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


_com = None


def _com_defs():
    """COM interface definitions, built once (imports comtypes lazily)."""
    global _com
    if _com is not None:
        return _com
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = [  # noqa: RUF012 - comtypes reads this class attribute
            COMMETHOD([], HRESULT, "GetBuffer", (["out"], ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))),
                      (["out"], ctypes.POINTER(ctypes.c_uint32)), (["out"], ctypes.POINTER(wintypes.DWORD)),
                      (["out"], ctypes.POINTER(ctypes.c_uint64)), (["out"], ctypes.POINTER(ctypes.c_uint64))),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], ctypes.c_uint32)),
            COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], ctypes.POINTER(ctypes.c_uint32))),
        ]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
        _methods_ = [  # noqa: RUF012 - comtypes reads this class attribute
            COMMETHOD([], HRESULT, "Initialize", (["in"], ctypes.c_int), (["in"], wintypes.DWORD),
                      (["in"], ctypes.c_int64), (["in"], ctypes.c_int64),
                      (["in"], ctypes.POINTER(WAVEFORMATEX)), (["in"], ctypes.POINTER(GUID))),
            COMMETHOD([], HRESULT, "GetBufferSize", (["out"], ctypes.POINTER(ctypes.c_uint32))),
            COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], ctypes.POINTER(ctypes.c_int64))),
            COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], ctypes.POINTER(ctypes.c_uint32))),
            COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], ctypes.c_int),
                      (["in"], ctypes.POINTER(WAVEFORMATEX)),
                      (["out"], ctypes.POINTER(ctypes.POINTER(WAVEFORMATEX)))),
            COMMETHOD([], HRESULT, "GetMixFormat", (["out"], ctypes.POINTER(ctypes.POINTER(WAVEFORMATEX)))),
            COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], ctypes.POINTER(ctypes.c_int64)),
                      (["out"], ctypes.POINTER(ctypes.c_int64))),
            COMMETHOD([], HRESULT, "Start"),
            COMMETHOD([], HRESULT, "Stop"),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE)),
            COMMETHOD([], HRESULT, "GetService", (["in"], ctypes.POINTER(GUID)),
                      (["out"], ctypes.POINTER(ctypes.POINTER(IUnknown)))),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [  # noqa: RUF012 - comtypes reads this class attribute
            COMMETHOD([], HRESULT, "Activate", (["in"], ctypes.POINTER(GUID)), (["in"], wintypes.DWORD),
                      (["in"], ctypes.c_void_p), (["out"], ctypes.POINTER(ctypes.POINTER(IUnknown)))),
            COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], wintypes.DWORD),
                      (["out"], ctypes.POINTER(ctypes.c_void_p))),
            COMMETHOD([], HRESULT, "GetId", (["out"], ctypes.POINTER(wintypes.LPWSTR))),
            COMMETHOD([], HRESULT, "GetState", (["out"], ctypes.POINTER(wintypes.DWORD))),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [  # noqa: RUF012 - comtypes reads this class attribute
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], ctypes.c_int), (["in"], wintypes.DWORD),
                      (["out"], ctypes.POINTER(ctypes.c_void_p))),
            COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], ctypes.c_int), (["in"], ctypes.c_int),
                      (["out"], ctypes.POINTER(ctypes.POINTER(IMMDevice)))),
        ]

    _com = (comtypes, GUID, IMMDeviceEnumerator, IMMDevice, IAudioClient, IAudioCaptureClient,
            GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
            GUID("{00000003-0000-0010-8000-00aa00389b71}"))
    return _com


class LoopbackCapture:
    """Mono float32 samples of what the default output device plays. Call every method
    from the same thread (the one that called ``open``)."""

    def __init__(self):
        self.rate = 0
        self.device_id = ""
        self._client = self._capture = None
        self._channels = 0
        self._dtype = None
        self._scale = 1.0

    def open(self):
        comtypes, GUID, Enumerator, _, AudioClient, CaptureClient, clsid, float_guid = _com_defs()
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass    # this thread already has COM (e.g. comtypes' own init on the main thread)
        enum = comtypes.CoCreateInstance(clsid, Enumerator, CLSCTX_ALL)
        device = enum.GetDefaultAudioEndpoint(0, 0)          # eRender, eConsole
        self.device_id = device.GetId()
        client = device.Activate(ctypes.byref(AudioClient._iid_), CLSCTX_ALL, None).QueryInterface(AudioClient)
        fmt_ptr = client.GetMixFormat()
        try:
            fmt = fmt_ptr.contents
            self.rate, self._channels = int(fmt.nSamplesPerSec), int(fmt.nChannels)
            bits, tag = int(fmt.wBitsPerSample), int(fmt.wFormatTag)
            is_float = tag == WAVE_FORMAT_IEEE_FLOAT
            if tag == WAVE_FORMAT_EXTENSIBLE:
                sub = GUID.from_address(ctypes.addressof(fmt) + ctypes.sizeof(WAVEFORMATEX) + 6)
                is_float = str(sub) == str(float_guid)
            if is_float and bits == 32:
                self._dtype, self._scale = np.float32, 1.0
            elif bits == 16:
                self._dtype, self._scale = np.int16, 1.0 / 32768
            elif bits == 32:
                self._dtype, self._scale = np.int32, 1.0 / 2147483648
            else:
                raise RuntimeError(f"unsupported mix format: {bits} bit, tag {tag:#x}")
            client.Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK,
                              REFTIMES_PER_SEC // 5, 0, fmt_ptr, None)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(fmt_ptr)
        self._capture = client.GetService(ctypes.byref(CaptureClient._iid_)).QueryInterface(CaptureClient)
        client.Start()
        self._client = client

    def read(self):
        """All samples captured since the last call, as mono float32 (may be empty)."""
        chunks = []
        while True:
            if self._capture.GetNextPacketSize() == 0:
                break
            data, frames, flags, _, _ = self._capture.GetBuffer()
            try:
                if frames:
                    if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                        chunks.append(np.zeros(frames, dtype=np.float32))
                    else:
                        n = frames * self._channels
                        raw = np.ctypeslib.as_array(
                            ctypes.cast(data, ctypes.POINTER(np.ctypeslib.as_ctypes_type(self._dtype))), (n,))
                        x = raw.astype(np.float32) * self._scale
                        chunks.append(x.reshape(frames, self._channels).mean(axis=1))
            finally:
                self._capture.ReleaseBuffer(frames)
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)

    def close(self):
        client, self._client, self._capture = self._client, None, None
        if client is not None:
            try:
                client.Stop()
            except Exception as e:
                log.debug("audio stop failed: %s", e)


class AudioEngine:
    """Background thread: capture -> analysis. Runs only while ``wanted()`` is true, so
    the sound device is not touched outside the music mode."""

    def __init__(self, wanted, capture_factory=LoopbackCapture):
        self._wanted = wanted
        self._factory = capture_factory
        self._lock = threading.Lock()
        self._history = deque()
        self._latest = SILENT_FEATURES
        self._stop = threading.Event()
        self._thread = None
        self.status = ""            # short description for the UI / log

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="TapsyncSHP-audio", daemon=True)
            self._thread.start()

    def stop(self, join=1.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(join)

    def latest(self):
        with self._lock:
            return self._latest

    def since(self, t):
        """Features newer than time ``t`` (oldest first)."""
        with self._lock:
            return [f for f in self._history if f.t > t]

    def _publish(self, feats):
        with self._lock:
            for f in feats:
                self._history.append(f)
            while self._history and self._history[0].t < feats[-1].t - HISTORY_S:
                self._history.popleft()
            self._latest = feats[-1]

    def _loop(self):
        cap = analyzer = None
        retry_at = 0.0
        while not self._stop.is_set():
            if not self._wanted():
                if cap is not None:
                    cap.close()
                    cap = analyzer = None
                    with self._lock:
                        self._latest = SILENT_FEATURES
                self._stop.wait(0.2)
                continue
            try:
                if cap is None:
                    if time.perf_counter() < retry_at:
                        self._stop.wait(0.2)
                        continue
                    cap = self._factory()
                    cap.open()
                    analyzer = MusicAnalyzer(cap.rate)
                    self.status = f"audio {cap.rate} Hz"
                    log.info("[audio] capturing system sound (WASAPI loopback, %d Hz)", cap.rate)
                samples = cap.read()
                now = time.perf_counter()
                if len(samples):
                    feats = analyzer.push(samples, t_end=now)
                    if feats:
                        self._publish(feats)
                else:
                    # Nothing is playing: loopback delivers no packets at all
                    with self._lock:
                        if now - self._latest.t > 0.3:
                            self._latest = SILENT_FEATURES
                self._stop.wait(HOP_S)
            except Exception as e:
                # Default device changed / unplugged / no output device: reopen later
                log.warning("[audio] capture error, retrying: %s", e)
                self.status = "audio not available"
                if cap is not None:
                    try:
                        cap.close()
                    except Exception as close_error:
                        log.debug("[audio] close failed: %s", close_error)
                cap = analyzer = None
                retry_at = time.perf_counter() + 2.0
        if cap is not None:
            cap.close()
