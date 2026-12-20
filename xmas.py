"""
Christmas lights mode for TapsyncSHP.

Scenes are built on the ideas of the classic holiday LED effects, above all
Mark Kriegsman's TwinkleFOX (FastLED): every light keeps its own clock, speed and
color, so twinkles never look synchronized, and lights dim the way incandescent
bulbs do (they turn warmer/redder as they fade instead of just darker).

- ``arbol``      classic tree string of big C9 bulbs: red, amber, green, blue, magenta,
                 each one glowing steadily with its own soft incandescent shimmer and an
                 occasional slow twinkle.
- ``hadas``      warm-white fairy lights twinkling at random (TwinkleFOX "fairy light").
- ``holly``      red and white twinkles over a deep holly-green background.
- ``baston``     candy cane: red and white stripes gliding slowly along the strip.
- ``guirnalda``  red / warm white / green chase, like a marquee garland.
- ``nieve``      cold blue night with snowflakes that sparkle and drift along the strip.
- ``chimenea``   cozy fireplace: flickering embers in orange and red.
- ``show``       all of the above in turns, with slow crossfades.

The strip takes ~4 updates per second, so every movement here is slow by design.
Colors are HSV rows (N, 3): hue 0-360, sat/val 0-100.
"""

from __future__ import annotations

import numpy as np

SCENES = (
    ("Árbol clásico (bombillas de colores)", "arbol"),
    ("Luces de hada (blanco cálido)", "hadas"),
    ("Destellos rojo y blanco sobre verde", "holly"),
    ("Bastón de caramelo", "baston"),
    ("Guirnalda rojo, blanco y verde", "guirnalda"),
    ("Nieve cayendo", "nieve"),
    ("Chimenea", "chimenea"),
    ("Show navideño (todas, una tras otra)", "show"),
)
SCENE_KEYS = tuple(k for _, k in SCENES)
DEFAULT_SCENE = "arbol"
SHOW_SCENE_S = 45.0       # "show": time per scene
SHOW_FADE_S = 4.0         # "show": crossfade between scenes

# Big C9 bulbs (painted glass): red, amber, green, blue, magenta, warm white
C9 = ((0, 100), (28, 100), (120, 100), (225, 100), (310, 85), (32, 55))
WARM_WHITE = (32, 58)     # incandescent warm white on an RGB strip
COLD_WHITE = (210, 12)


def normalize_scene(value):
    value = str(value or "").strip().lower()
    return value if value in SCENE_KEYS else DEFAULT_SCENE


def _hash01(*keys):
    """Deterministic pseudo-random numbers in [0, 1) from integer arrays (broadcast)."""
    x = np.uint64(0x9E3779B97F4A7C15)
    with np.errstate(over="ignore"):         # wrap-around is the point of the hash
        for k in keys:
            x = x ^ (np.asarray(k).astype(np.int64).astype(np.uint64) + np.uint64(0x632BE59BD9B4E019))
            x = x * np.uint64(0xBF58476D1CE4E5B9)
            x = x ^ (x >> np.uint64(29))
    return (x >> np.uint64(11)).astype(np.float64) / float(1 << 53)


def _noise(t, idx, rate, salt):
    """Smooth value noise in [0, 1] per row: random targets ``rate`` times per second,
    eased between them (cosine), so lights drift instead of jumping."""
    x = t * rate + _hash01(idx, salt) * 1000.0
    k = np.floor(x)
    a, b = _hash01(idx, k, salt), _hash01(idx, k + 1, salt)
    f = (1 - np.cos((x - k) * np.pi)) / 2
    return a + (b - a) * f


def incandescent(h, s, v):
    """Dim like a filament: below half brightness the color slides towards orange-red
    and saturates (TwinkleFOX's COOL_LIKE_INCANDESCENT idea)."""
    h, s, v = np.asarray(h, float), np.asarray(s, float), np.asarray(v, float)
    dim = np.clip((50.0 - v) / 50.0, 0.0, 1.0)
    warm = (h < 70) | (h > 330) | (s < 70)                 # only warm / white bulbs redden
    target_h = np.where(h > 330, 360.0, 12.0)
    h2 = np.where(warm, h + (target_h - h) * dim * 0.6, h) % 360.0
    s2 = np.where(warm, s + (100.0 - s) * dim * 0.7, s)
    return h2, s2, v


def _twinkles(t, idx, density, period_lo, period_hi, salt):
    """TwinkleFOX-style: every light has its own speed and phase; in each of its cycles it
    lights up (quick rise, slow fade) with probability ``density``.
    Returns (brightness 0-1, cycle number) per row."""
    period = period_lo + (period_hi - period_lo) * _hash01(idx, salt, 1)
    x = t / period + _hash01(idx, salt, 2)
    cycle = np.floor(x)
    c = x - cycle
    wave = np.where(c < 0.18, c / 0.18, np.exp(-(c - 0.18) * 4.5))
    wave = np.where(c > 0.85, wave * (1.0 - (c - 0.85) / 0.15), wave)
    on = _hash01(idx, cycle, salt, 3) < density
    return np.where(on, wave, 0.0), cycle


class ChristmasLights:
    """Draws the Christmas scenes on the mapped rows of one device (in strip order)."""

    def __init__(self, mapped):
        self.mapped = np.asarray(mapped, dtype=bool)
        self.n = len(self.mapped)
        rows = np.flatnonzero(self.mapped)
        self.rows = rows if len(rows) else np.arange(self.n)
        self.idx = np.arange(len(self.rows))

    def render(self, scene, t):
        """(values (N, 3) HSV float, off mask (N,)) of ``scene`` at time ``t`` (seconds)."""
        if scene == "show":
            h, s, v = self._show(t)
        else:
            h, s, v = self._scene(scene, t)
        out = np.zeros((self.n, 3))
        out[:, 1] = 1.0
        out[self.rows, 0] = np.mod(h, 360.0)
        out[self.rows, 1] = np.clip(s, 1.0, 100.0)
        out[self.rows, 2] = np.clip(v, 0.0, 100.0)
        off = out[:, 2] < 0.5
        off[np.setdiff1d(np.arange(self.n), self.rows)] = True
        return out, off

    # -- scenes ---------------------------------------------------------------

    def _scene(self, scene, t):
        return getattr(self, "_" + scene, self._arbol)(t)

    def _show(self, t):
        order = [k for k in SCENE_KEYS if k != "show"]
        slot = t / SHOW_SCENE_S
        i = int(slot) % len(order)
        cur = self._scene(order[i], t)
        into = (slot - int(slot)) * SHOW_SCENE_S
        if into > SHOW_FADE_S:
            return cur
        prev = self._scene(order[i - 1], t)
        w = 0.5 - 0.5 * np.cos(np.pi * into / SHOW_FADE_S)
        return _mix(prev, cur, w)

    def _arbol(self, t):
        i = self.idx
        color = np.array(C9)[i % len(C9)]          # bulbs alternate colors along the string
        shimmer = 0.88 + 0.12 * _noise(t, i, 0.7, 11)
        tw, _ = _twinkles(t, i, 0.25, 3.0, 6.0, 12)
        v = 100.0 * shimmer * (0.72 + 0.28 * tw)
        return incandescent(color[:, 0], color[:, 1], v)

    def _hadas(self, t):
        i = self.idx
        tw, _ = _twinkles(t, i, 0.7, 2.0, 4.5, 21)
        glow = 0.16 + 0.07 * _noise(t, i, 0.4, 22)
        v = 100.0 * np.maximum(glow, tw)
        return incandescent(np.full(len(i), WARM_WHITE[0]), np.full(len(i), WARM_WHITE[1]), v)

    def _holly(self, t):
        i = self.idx
        tw, cycle = _twinkles(t, i, 0.45, 2.2, 4.5, 31)
        white = _hash01(i, cycle, 32) < 0.35
        h = np.where(tw > 0.05, np.where(white, WARM_WHITE[0], 0.0), 135.0)
        s = np.where(tw > 0.05, np.where(white, WARM_WHITE[1], 100.0), 90.0)
        base = 14.0 + 4.0 * _noise(t, i, 0.3, 33)
        v = np.maximum(base, 100.0 * tw)
        return h, s, v

    def _baston(self, t):
        x = self.idx / 3.2 - t * 0.35            # stripes about 3 lights wide, gliding slowly
        stripe = 0.5 + 0.5 * np.cos(x * np.pi)
        red = np.clip((stripe - 0.35) / 0.3, 0.0, 1.0)  # soft edge between red and white
        n = len(self.idx)
        white = (np.full(n, 35.0), np.full(n, 22.0), np.full(n, 72.0))
        return _mix(white, (np.zeros(n), np.full(n, 100.0), np.full(n, 88.0)), red)

    def _guirnalda(self, t):
        colors = np.array([(0, 100), WARM_WHITE, (120, 100)], dtype=float)
        step = t / 1.0                             # one step per second
        k = int(np.floor(step))
        f = step - k
        ease = (1 - np.cos(np.clip(f / 0.4, 0, 1) * np.pi)) / 2    # quick soft move, then rest
        group = self.idx // 2                      # two lights per color
        cur = colors[(group + k) % 3]
        nxt = colors[(group + k + 1) % 3]
        h, s, v = _mix((cur[:, 0], cur[:, 1], np.full(len(self.idx), 85.0)),
                       (nxt[:, 0], nxt[:, 1], np.full(len(self.idx), 85.0)), ease)
        return incandescent(h, s, v)

    def _nieve(self, t):
        i = self.idx
        n = max(len(i), 1)
        base_v = 10.0 + 4.0 * _noise(t, i, 0.25, 41)
        h = np.full(n, 215.0)
        s = np.full(n, 70.0)
        v = base_v.copy()
        # Flakes: each one appears, drifts a few lights along the strip and melts away
        for f in range(max(3, n // 8)):
            life = 3.0 + 2.0 * _hash01(f, 42)
            x = t / life + _hash01(f, 43)
            cycle = np.floor(x)
            c = x - cycle
            start = _hash01(f, cycle, 44) * n
            pos = start + c * (2.0 + 3.0 * _hash01(f, 45)) * np.where(_hash01(f, cycle, 46) < 0.5, -1, 1)
            amp = np.sin(np.pi * c) ** 1.5
            glow = amp * np.exp(-((i - pos % n) / 0.8) ** 2)
            bright = 100.0 * glow
            take = bright > v
            v = np.where(take, bright, v)
            s = np.where(take, COLD_WHITE[1] + (s - COLD_WHITE[1]) * (1 - glow), s)
            h = np.where(take, COLD_WHITE[0], h)
        return h, s, v

    def _chimenea(self, t):
        i = self.idx
        heat = 0.5 * _noise(t, i, 1.4, 51) + 0.5 * _noise(t, i // 3, 0.6, 52)
        h = 4.0 + 30.0 * heat                       # deep red -> orange -> yellow-orange
        s = 100.0 - 15.0 * np.clip(heat - 0.7, 0, 1) / 0.3
        v = 25.0 + 75.0 * heat ** 1.3
        return h, s, v


def _mix(a, b, w):
    """Blend two (h, s, v) scenes as light (chroma vectors), ``w`` = share of ``b``."""
    def vec(h, s, v):
        r = np.asarray(s) * np.asarray(v) / 100.0
        ang = np.radians(h)
        return r * np.cos(ang), r * np.sin(ang), np.asarray(v, float)

    ax, ay, av = vec(*a)
    bx, by, bv = vec(*b)
    x, y, v = ax + (bx - ax) * w, ay + (by - ay) * w, av + (bv - av) * w
    h = np.degrees(np.arctan2(y, x)) % 360.0
    s = np.clip(np.hypot(x, y) / np.maximum(v, 1e-6) * 100.0, 0.0, 100.0)
    return h, s, v
