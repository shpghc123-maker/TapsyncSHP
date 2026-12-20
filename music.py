"""
Music-reactive effects ("graphic equalizer" mode) for TapsyncSHP.

The effects follow the most used audio-reactive LED designs:
- ``ecualizador``  graphic equalizer: one bar per frequency band (WLED "GEQ"),
  bass in the middle of the strip, treble at both ends.
- ``vumetro``      VU meter with a falling peak (WLED "Gravimeter").
- ``energia``      bass/mid/treble widths growing from the middle with mixed colors
                   (scottlawsonbc/audio-reactive-led-strip "Energy").
- ``onda``         waves scrolling out from the middle, colored by the dominant
                   frequencies (scottlawsonbc "Scroll").
- ``golpes``       every strong hit (kick drum, clap, snare) sends a wave of light from
                   the middle of the strip to both ends, changing color as it travels
                   (WLED "Ripple Peak" / shockwave style).
- ``pulso``        the whole strip flashes on every beat and changes color with it
                   (WLED "DJ Light" / "Ripple Peak" style beat effects).
- ``pantalla``     the screen colors (like the video mode) pumped by the music.

An L930 strip takes ~4 updates per second, so effects keep their own state at the
audio rate (100 Hz, ``advance``) and the sender only samples it (``render``). Beat
effects render the beat phase predicted for the moment the light will actually change
(``now + lead``), so they land on the beat instead of ~0.3 s after it.

Colors are HSV rows (N, 3) like the rest of the app: hue 0-360, sat/val 0-100.
"""

from __future__ import annotations

import numpy as np

from audio import N_BANDS, beat_phase

EFFECTS = (
    ("Ecualizador (barras por frecuencia)", "ecualizador"),
    ("Vúmetro con gravedad", "vumetro"),
    ("Energía desde el centro", "energia"),
    ("Ondas desde el centro", "onda"),
    ("Ondas de golpe (bombo y aplauso)", "golpes"),
    ("Pulso al ritmo", "pulso"),
    ("Pantalla al ritmo", "pantalla"),
)
EFFECT_KEYS = tuple(k for _, k in EFFECTS)
DEFAULT_EFFECT = "ecualizador"

# Palettes: (hue, sat) stops spread over 0-1. "pantalla" takes them from the screen.
PALETTES = (
    ("Arcoíris", "arcoiris"),
    ("Fuego", "fuego"),
    ("Océano", "oceano"),
    ("Neón fiesta", "neon"),
    ("Atardecer", "atardecer"),
    ("Colores de la pantalla", "pantalla"),
)
PALETTE_KEYS = tuple(k for _, k in PALETTES)
DEFAULT_PALETTE = "arcoiris"
_STOPS = {
    "arcoiris": [(h, 100) for h in range(0, 361, 30)],
    "fuego": [(0, 100), (10, 100), (22, 100), (35, 100), (48, 85), (55, 55)],
    "oceano": [(165, 100), (185, 95), (200, 100), (220, 100), (240, 90), (260, 80)],
    "neon": [(300, 100), (325, 100), (190, 100), (270, 100), (160, 100), (300, 100)],
    "atardecer": [(280, 70), (320, 85), (345, 95), (5, 100), (25, 100), (42, 95)],
}

IDLE_V = 6.0          # percent: dim glow while nothing is playing
SILENCE_HOLD_S = 1.0  # music must be silent this long before the idle glow
BEAT_DECAY_S = 0.28   # how long a beat flash takes to fade (kept above the send interval)
BEAT_ATTACK_S = 0.06  # the flash starts rising this long before the beat (absorbs send jitter)
SCROLL_SPEED = 0.9    # "onda": fraction of half the strip travelled per second
VU_GRAVITY = 1.6      # "vumetro": peak acceleration (strip halves per s²)
WAVE_SPEED = 1.1      # "golpes": strip halves travelled per second by each wave
WAVE_WIDTH = 0.13     # "golpes": half-width of the wave front (share of half the strip)
WAVE_TAIL = 0.22      # "golpes": length of the fading tail behind the front
WAVE_LIFE_S = 1.3     # "golpes": a wave fades out over this time
WAVE_COLOR_TRAVEL = 0.35  # "golpes": palette distance a wave's color moves from center to end
MAX_WAVES = 10


def normalize_effect(value):
    value = str(value or "").strip().lower()
    return value if value in EFFECT_KEYS else DEFAULT_EFFECT


def normalize_palette(value):
    value = str(value or "").strip().lower()
    return value if value in PALETTE_KEYS else DEFAULT_PALETTE


def _vec(h, s):
    a = np.radians(h)
    return np.stack([s * np.cos(a), s * np.sin(a)], axis=-1)


def _hs(v):
    return (np.degrees(np.arctan2(v[..., 1], v[..., 0])) % 360.0), np.clip(np.hypot(v[..., 0], v[..., 1]), 0, 100)


def beat_flash(latest, t):
    """0-1 brightness of a beat flash at time ``t``: quick rise just before each
    (predicted) beat, exponential fade after it."""
    phase, _ = beat_phase(latest, t)
    period = latest.period if latest.period > 0 else 0.5
    decay = float(np.exp(-phase * period / BEAT_DECAY_S))
    rise = float(np.clip(1.0 - (1.0 - phase) * period / BEAT_ATTACK_S, 0.0, 1.0)) if phase < 1 else 0.0
    return max(decay, rise)


def palette_lookup(name, u, screen=None):
    """(hue, sat) arrays for positions ``u`` (0-1, any shape) in palette ``name``.
    ``screen``: (hues, sats) of the screen along the strip, used by "pantalla"."""
    u = np.clip(np.asarray(u, dtype=np.float64), 0.0, 1.0)
    if name == "pantalla" and screen is not None and len(screen[0]):
        stops = list(zip(screen[0], screen[1]))
    else:
        stops = _STOPS.get(name, _STOPS["arcoiris"])
    hs = np.array(stops, dtype=np.float64)
    if name == "arcoiris":
        return (u * 360.0) % 360.0, np.full(u.shape, 100.0)
    x = np.linspace(0.0, 1.0, len(hs))
    vec = _vec(hs[:, 0], hs[:, 1])   # interpolate as colors, not as hue numbers
    vx = np.interp(u, x, vec[:, 0])
    vy = np.interp(u, x, vec[:, 1])
    return _hs(np.stack([vx, vy], axis=-1))


class MusicVisualizer:
    """State and drawing of one device's music effect.

    ``mapped``: bool mask (N,) of the rows that are on the screen border, in strip order;
    effects are laid out along those rows (the middle of the run is the "center").
    """

    def __init__(self, mapped):
        self.mapped = np.asarray(mapped, dtype=bool)
        self.n = len(self.mapped)
        idx = np.flatnonzero(self.mapped)
        if len(idx) == 0:
            idx = np.arange(self.n)
        self.rows = idx
        m = len(idx)
        self.u = (np.arange(m) + 0.5) / m                 # 0-1 along the mapped run
        self.d = np.abs(self.u - 0.5) * 2.0               # 0 in the middle, 1 at the ends
        self.last_t = 0.0
        self.silent_since = 0.0
        self.vu_level = self.vu_peak = self.vu_speed = 0.0
        self.emit = []                                    # "onda": (t, x, y, v) history
        self.palette_shift = 0.0
        self.waves = []                                   # "golpes": (t, hit number, kind, strength)

    # -- state at the audio rate --------------------------------------------------

    def advance(self, features):
        """Step the effect state with every AudioFeatures newer than the last one seen."""
        for f in features:
            if f.t <= self.last_t:
                continue
            dt = min(0.05, f.t - self.last_t) if self.last_t else 0.01
            self.last_t = f.t
            if f.silent:
                self.silent_since = self.silent_since or f.t
            else:
                self.silent_since = 0.0
            # VU meter: level follows fast, the peak falls with gravity
            self.vu_level += (0.6 if f.level > self.vu_level else 0.12) * (f.level - self.vu_level)
            if self.vu_level >= self.vu_peak:
                self.vu_peak, self.vu_speed = self.vu_level, 0.0
            else:
                self.vu_speed += VU_GRAVITY * dt
                self.vu_peak = max(self.vu_level, self.vu_peak - self.vu_speed * dt)
            # Waves: emit the current color in the middle (dominant band -> palette position)
            w = f.bands + 1e-6
            pos = float((w * np.linspace(0, 1, N_BANDS)).sum() / w.sum())
            self.emit.append((f.t, pos, min(1.0, 0.25 + 0.9 * max(f.bass, f.level * 0.8))))
            self.palette_shift = (self.palette_shift + dt * 0.02) % 1.0
            if f.hit:
                self.waves.append((f.t, f.hits, f.hit, f.hit_strength))
                del self.waves[:-MAX_WAVES]
        self.waves = [w for w in self.waves if self.last_t - w[0] < WAVE_LIFE_S + 0.5]
        horizon = self.last_t - 1.0 / SCROLL_SPEED - 0.2
        while len(self.emit) > 2 and self.emit[0][0] < horizon:
            self.emit.pop(0)

    # -- drawing (at the device's send rate) --------------------------------------

    def render(self, effect, palette, latest, now, lead=0.0, screen=None):
        """(values (N, 3) HSV float, off mask (N,)) for time ``now``.

        ``latest``: newest AudioFeatures. ``lead``: seconds until the light will really
        change (beat effects render that moment). ``screen``: (values, off) of the screen
        colors for this device (video pipeline), used by "pantalla" effect/palette."""
        screen_hs = None
        if screen is not None:
            sv, soff = screen
            sv = np.asarray(sv, dtype=np.float64)[self.rows]
            keep = ~np.asarray(soff, dtype=bool)[self.rows]
            if keep.any():
                screen_hs = (sv[keep, 0], np.where(sv[keep, 2] > 3, sv[keep, 1], 0.0))
        m = len(self.rows)
        h = np.zeros(m)
        s = np.full(m, 100.0)
        v = np.zeros(m)

        idle = latest.silent and self.silent_since and now - self.silent_since > SILENCE_HOLD_S
        if idle or latest.t == 0.0:
            h, s = palette_lookup(palette, (self.u + self.palette_shift) % 1.0, screen_hs)
            v = np.full(m, IDLE_V * (0.75 + 0.25 * np.sin(now * 1.3)))
        elif effect == "ecualizador":
            band = np.minimum((self.d * N_BANDS).astype(int), N_BANDS - 1)
            h, s = palette_lookup(palette, band / (N_BANDS - 1), screen_hs)
            v = 100.0 * latest.bands[band]
        elif effect == "vumetro":
            h, s = palette_lookup(palette, self.d, screen_hs)
            edge = np.clip((self.vu_level - self.d) * 12.0 + 0.5, 0.0, 1.0)     # soft bar end
            peak = np.clip(1.0 - np.abs(self.d - self.vu_peak) * 14.0, 0.0, 1.0)
            v = 100.0 * np.maximum(edge * (0.35 + 0.65 * self.vu_level), peak)
        elif effect == "energia":
            parts = ((latest.bass, 0.05), (latest.mid, 0.5), (latest.treble, 0.9))
            acc = np.zeros((m, 2))
            val = np.zeros(m)
            for level, u in parts:
                hh, ss = palette_lookup(palette, u, screen_hs)
                inside = np.clip((level * 1.05 - self.d) * 8.0 + 0.5, 0.0, 1.0) * level
                acc += inside[:, None] * _vec(hh, ss)
                val = np.maximum(val, inside)
            h, s = _hs(acc / np.maximum(val, 1e-6)[:, None])
            v = 100.0 * val
        elif effect == "onda":
            if self.emit:
                hist = np.array(self.emit)
                delay = self.d / SCROLL_SPEED
                at = np.interp(now - delay, hist[:, 0], hist[:, 1])
                lv = np.interp(now - delay, hist[:, 0], hist[:, 2])
                h, s = palette_lookup(palette, at, screen_hs)
                v = 100.0 * lv * (1.0 - 0.35 * self.d)
        elif effect == "golpes":
            # Waves are drawn where they will be when the strip changes (now + lead)
            tw = now + lead
            acc = np.zeros((m, 2))
            val = np.zeros(m)
            for t0, number, kind, strength in self.waves:
                age = tw - t0
                if age < 0 or age > WAVE_LIFE_S:
                    continue
                r = age * WAVE_SPEED
                ahead = self.d - r
                front = np.exp(-(ahead / WAVE_WIDTH) ** 2)
                tail = np.where(ahead < 0, np.exp(ahead / WAVE_TAIL) * 0.45, 0.0)
                amp = (0.45 + 0.55 * strength) * np.exp(-age / (WAVE_LIFE_S * 0.6))
                amp *= np.clip((1.15 - r) / 0.25, 0.0, 1.0)     # fades out past the ends
                inten = amp * np.maximum(front, tail)
                base = (number * 0.137 + (0.5 if kind == "clap" else 0.0)) % 1.0
                hh, ss = palette_lookup(palette, (base + self.d * WAVE_COLOR_TRAVEL) % 1.0, screen_hs)
                acc += inten[:, None] * _vec(hh, ss)
                val = np.maximum(val, inten)
            glow_h, glow_s = palette_lookup(palette, (self.u + self.palette_shift) % 1.0, screen_hs)
            glow = 3.0 + 8.0 * latest.bass                   # faint bed between hits
            h, s = _hs(acc / np.maximum(val, 1e-6)[:, None])
            dark = val < 1e-3
            h = np.where(dark, glow_h, h)
            s = np.where(dark, glow_s, s)
            v = np.maximum(100.0 * np.minimum(val, 1.0), glow)
        elif effect == "pulso":
            phase, beats = beat_phase(latest, now + lead)
            flash = beat_flash(latest, now + lead)
            if phase > 1.0 - BEAT_ATTACK_S / max(latest.period, 0.25) and phase < 1.0:
                beats += 1          # rising into the next beat: show its color already
            u = (beats * 0.17 + self.u * 0.25) % 1.0
            h, s = palette_lookup(palette, u, screen_hs)
            v = np.full(m, 100.0 * max(0.12 + 0.88 * flash, 0.7 * latest.bass))
        else:  # "pantalla": screen colors pumped by the music
            pump = max(latest.level, beat_flash(latest, now + lead))
            if screen is not None:
                sv = np.asarray(screen[0], dtype=np.float64)[self.rows]
                soff = np.asarray(screen[1], dtype=bool)[self.rows]
                h, s = sv[:, 0], sv[:, 1]
                v = np.where(soff, 0.0, sv[:, 2]) * (0.3 + 0.7 * pump)
            else:
                h, s = palette_lookup(palette, self.u, None)
                v = np.full(m, 100.0 * pump)

        out = np.zeros((self.n, 3))
        out[:, 1] = 1.0
        h = np.mod(h, 360.0)
        out[self.rows, 0] = np.where(h >= 360.0, 0.0, h)   # float rounding can give exactly 360
        out[self.rows, 1] = np.maximum(1.0, s)
        out[self.rows, 2] = np.clip(v, 0.0, 100.0)
        off = out[:, 2] < 0.5
        off[~np.isin(np.arange(self.n), self.rows)] = True
        return out, off
