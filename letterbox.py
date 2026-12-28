"""Black-bar (letterbox / pillarbox) cropping for TapsyncSHP.

Pure helpers (no Qt / mss): the capture thread resolves the configured mode to
a pixel crop for the captured frame and samples borders on the active region
``img[t:h - b, l:w - r]`` only.

Config (``"letterbox"`` key of tapo_devices.json)::

    {"mode": "off" | "preset:<name>" | "custom" | "auto",
     "top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0}   # fractions 0-0.45

``top``..``right`` are only used by ``custom``. ``auto`` detects the bars from
the picture (``detect_bars``) and stabilizes them over time
(``LetterboxTracker``); a config without a ``"letterbox"`` key defaults to
``auto``.
"""

import math
import time

import numpy as np

PRESETS = {  # name: content aspect ratio
    "1.85:1": 1.85, "2.00:1": 2.0, "2.35:1": 2.35, "2.39:1": 2.39, "4:3": 4 / 3,
}

MODE_OFF = "off"
MODE_CUSTOM = "custom"
MODE_AUTO = "auto"
PRESET_PREFIX = "preset:"

MAX_BAR_FRAC = 0.45          # per side
MIN_ACTIVE_FRAC = 0.30       # active region must keep >= 30 % of height and width
SIDES = ("top", "bottom", "left", "right")
NO_CROP = (0, 0, 0, 0)

AUTO_MAX_BAR_FRAC = 0.35     # auto detection never crops more than this per side

# New installs (no "letterbox" key) start in auto; a saved config is respected.
DEFAULT_LETTERBOX = {"mode": MODE_AUTO, "top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0}


def _clamp_frac(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return min(MAX_BAR_FRAC, max(0.0, value))


def normalize_config(raw):
    """Return a valid letterbox config dict from anything read from JSON."""
    cfg = dict(DEFAULT_LETTERBOX)
    if not isinstance(raw, dict):
        return cfg
    cfg["mode"] = MODE_OFF  # a saved but invalid mode falls back to off, not auto
    mode = raw.get("mode", MODE_OFF)
    if isinstance(mode, str) and (
        mode in (MODE_OFF, MODE_CUSTOM, MODE_AUTO)
        or (mode.startswith(PRESET_PREFIX) and mode[len(PRESET_PREFIX):] in PRESETS)
    ):
        cfg["mode"] = mode
    for side in SIDES:
        cfg[side] = _clamp_frac(raw.get(side, 0.0))
    return cfg


def preset_mode(name):
    return PRESET_PREFIX + name


def bars_for_ratio(content_ratio, screen_w, screen_h):
    """Bar fractions (top, bottom, left, right) for content of ``content_ratio``
    shown fitted on a ``screen_w`` x ``screen_h`` display."""
    if screen_w <= 0 or screen_h <= 0 or content_ratio <= 0:
        return 0.0, 0.0, 0.0, 0.0
    rs = screen_w / screen_h
    if content_ratio > rs:
        v = (1.0 - rs / content_ratio) / 2.0
        return v, v, 0.0, 0.0
    if content_ratio < rs:
        h = (1.0 - content_ratio / rs) / 2.0
        return 0.0, 0.0, h, h
    return 0.0, 0.0, 0.0, 0.0


def resolve_fracs(cfg, screen_w, screen_h):
    """Bar fractions (top, bottom, left, right) for a config on a given display."""
    cfg = normalize_config(cfg)
    mode = cfg["mode"]
    if mode.startswith(PRESET_PREFIX):
        return bars_for_ratio(PRESETS[mode[len(PRESET_PREFIX):]], screen_w, screen_h)
    if mode == MODE_CUSTOM:
        return tuple(cfg[s] for s in SIDES)
    return 0.0, 0.0, 0.0, 0.0  # off; auto is resolved at runtime by LetterboxTracker


def _fit_pair(a, b, length):
    """Shrink a pair of opposite crops so at least MIN_ACTIVE_FRAC of length remains."""
    max_total = length - max(1, math.ceil(MIN_ACTIVE_FRAC * length))
    max_total = max(0, max_total)
    if a + b <= max_total:
        return a, b
    if a + b == 0:
        return 0, 0
    scale = max_total / (a + b)
    a2 = int(a * scale)
    return a2, min(int(b * scale), max_total - a2)


def crop_px(frac_tuple, img_w, img_h):
    """Pixel crop (t, b, l, r) for fractions (top, bottom, left, right) on an
    ``img_w`` x ``img_h`` frame. Each side is clamped to 0-45 % and opposite sides
    are shrunk together so the active region keeps >= 30 % of each dimension."""
    img_w, img_h = int(img_w), int(img_h)
    if img_w <= 0 or img_h <= 0:
        return NO_CROP
    top, bottom, left, right = (_clamp_frac(f) for f in frac_tuple)
    t, b = _fit_pair(round(top * img_h), round(bottom * img_h), img_h)
    l, r = _fit_pair(round(left * img_w), round(right * img_w), img_w)
    return t, b, l, r


def crop_fracs(crop, img_w, img_h):
    """Inverse of crop_px: pixel crop -> fractions (for display)."""
    t, b, l, r = crop
    if img_w <= 0 or img_h <= 0:
        return 0.0, 0.0, 0.0, 0.0
    return t / img_h, b / img_h, l / img_w, r / img_w


def _ratio_text(fracs, screen_size):
    """"≈2.39:1" (preset name when within 1 %) for the active region, or ""."""
    if not screen_size:
        return ""
    sw, sh = screen_size
    top, bottom, left, right = fracs
    aw, ah = sw * (1 - left - right), sh * (1 - top - bottom)
    if aw <= 0 or ah <= 0:
        return ""
    ratio = aw / ah
    for name, preset in PRESETS.items():
        if abs(ratio / preset - 1) <= 0.01:
            return f" (≈{name})"
    return f" (≈{ratio:.2f}:1)"


def describe(fracs, mode=MODE_OFF, screen_size=None, detecting=True):
    """Short status text for the crop in effect, e.g. "Barras negras: 12.8 % ↕".

    In auto mode the text is marked "(auto)" and includes the detected content
    aspect ratio when ``screen_size`` (w, h) is given; ``detecting=False`` (app
    not running) shows that detection only happens while capturing."""
    auto = mode == MODE_AUTO
    if auto and not detecting:
        return "Barras negras: automático (detecta al sincronizar)"
    tag = " (auto)" if auto else ""
    top, bottom, left, right = fracs
    vert = top > 0 or bottom > 0
    horiz = left > 0 or right > 0
    if not vert and not horiz:
        return "Barras negras (auto): 0 %" if auto else "Barras negras: no se recortan"

    def pct(v):
        return f"{v * 100:.1f} %"

    ratio = _ratio_text(fracs, screen_size) if auto else ""
    if vert and not horiz and abs(top - bottom) < 0.0005:
        return f"Barras negras{tag}: {pct(top)} ↕{ratio}"
    if horiz and not vert and abs(left - right) < 0.0005:
        return f"Barras negras{tag}: {pct(left)} ↔{ratio}"
    return f"Recorte{tag}: ↑{pct(top)} ↓{pct(bottom)} ←{pct(left)} →{pct(right)}{ratio}"


# -----------------------------
# Auto mode: detection + temporal stabilization
# -----------------------------

SUBTITLE_IGNORE_FRAC = 0.40  # central share of columns ignored for the bottom bar


def _refine(profile, k):
    """Sub-cell position of a bar/content boundary whose first content cell is ``k``.

    The boundary cell is partially covered by the picture, so its mean level sits
    between the bar (cell k-1) and the content (cell k+1); the ratio is the
    covered share. Stays within cell k, so it can only improve on ``k``."""
    if k <= 0 or k + 1 >= len(profile):
        return float(k)
    bar, edge, inner = float(profile[k - 1]), float(profile[k]), float(profile[k + 1])
    if inner - bar <= 1.0:
        return float(k)
    cov = min(1.0, max(0.0, (edge - bar) / (inner - bar)))
    return k + 1.0 - cov


def detect_bars(small_rgb, black=18, min_content_frac=0.25, max_frac=AUTO_MAX_BAR_FRAC,
                coverage=(1.0, 1.0)):
    """Detect letterbox / pillarbox bars on a reduced frame.

    small_rgb: reduced frame (e.g. 120x67x3 from ``color.downsample_area``),
    float32 0-255 or uint8, any channel order (only max(R, G, B) is used).
    coverage: (rows, cols) share of the full frame the reduced grid covers
    (e.g. 67*16/1080), so the returned fractions refer to the full frame.

    Returns (top, bottom, left, right) as FRACTIONS of the full height/width, each
    limited to ``max_frac``, or None when the screen is (almost) all black and no
    decision should be taken.

    A row/column is picture content when more than ``min_content_frac`` of its
    cells are brighter than ``black``. This already ignores rows holding only
    subtitles or logos (centered text, < 25 % of the width). In addition, the
    bottom bar is evaluated on the side columns only: the central 40 % of the
    active width is ignored there, so wider subtitles drawn inside the bottom
    bar do not shrink it. Boundaries are refined below one reduced cell from the
    level of the partially covered cell.
    """
    a = np.asarray(small_rgb)
    lum = np.maximum(np.maximum(a[..., 0], a[..., 1]), a[..., 2]) if a.ndim == 3 else a
    h, w = lum.shape
    if h < 4 or w < 4:
        return None
    lum = lum.astype(np.float32, copy=False)
    content = lum > black

    col_ok = content.mean(axis=0) > min_content_frac
    if not col_ok.any():
        return None
    left = int(np.argmax(col_ok))
    right = int(np.argmax(col_ok[::-1]))
    c0, c1 = left, w - right

    row_ok = content[:, c0:c1].mean(axis=1) > min_content_frac
    if not row_ok.any():
        return None
    top = int(np.argmax(row_ok))

    aw = c1 - c0
    m0 = c0 + round(aw * (1 - SUBTITLE_IGNORE_FRAC) / 2)
    m1 = c1 - round(aw * (1 - SUBTITLE_IGNORE_FRAC) / 2)
    side_cols = np.r_[c0:m0, m1:c1]
    bottom_lum = lum[:, side_cols] if side_cols.size else lum[:, c0:c1]
    bottom_ok = (bottom_lum > black).mean(axis=1) > min_content_frac
    bottom_ok[:top] = False
    if not bottom_ok.any():
        bottom_ok = row_ok
    bottom = int(np.argmax(bottom_ok[::-1]))

    row_prof = lum[:, c0:c1].mean(axis=1)
    col_prof = lum[top:h - bottom].mean(axis=0) if h - bottom > top else lum.mean(axis=0)
    top_c = _refine(row_prof, top)
    bottom_c = _refine(bottom_lum.mean(axis=1)[::-1], bottom)
    left_c = _refine(col_prof, left)
    right_c = _refine(col_prof[::-1], right)

    sy, sx = coverage
    fracs = (
        top_c / h * sy,
        1.0 - (h - bottom_c) / h * sy,
        left_c / w * sx,
        1.0 - (w - right_c) / w * sx,
    )
    # A side with no detected bar stays 0 even if the grid does not reach the frame edge
    fracs = tuple(0.0 if cells == 0 else f for cells, f in zip((top, bottom, left, right), fracs))
    return tuple(min(max_frac, max(0.0, f)) for f in fracs)


class LetterboxTracker:
    """Turns noisy ``detect_bars`` results into a stable crop (``crop_frac``).

    - Detection runs at most every ``interval`` s (``update`` is cheap otherwise).
    - Asymmetric hysteresis: a larger active region (picture appears inside the
      current bars, e.g. the movie ends) is applied immediately; larger bars are
      applied only after ``stable_s`` of consecutive detections agreeing within
      ``tol``, so fades to black and dark scenes do not shrink the region.
    - An all-black frame (``None``) keeps the current crop and resets the
      stability counter.
    - Each side snaps to the bar of a known preset (or 0) within ``snap_tol`` for
      the captured resolution, otherwise it is rounded to ``round_step``.
    - Each side is capped at AUTO_MAX_BAR_FRAC; ``crop_px`` keeps >= 30 % active.
    """

    def __init__(self, screen_w, screen_h, interval=0.25, stable_s=1.5, tol=0.01,
                 snap_tol=0.01, round_step=0.005, max_frac=AUTO_MAX_BAR_FRAC):
        self.interval = interval
        self.stable_s = stable_s
        self.tol = tol
        self.snap_tol = snap_tol
        self.round_step = round_step
        self.max_frac = max_frac
        self.crop_frac = (0.0, 0.0, 0.0, 0.0)
        self.last_detection = None
        vert, horiz = {0.0}, {0.0}
        for ratio in PRESETS.values():
            t, _, l, _ = bars_for_ratio(ratio, screen_w, screen_h)
            if t > 0:
                vert.add(t)
            if l > 0:
                horiz.add(l)
        self._snaps = (sorted(vert), sorted(vert), sorted(horiz), sorted(horiz))
        self._next_at = None
        self._pending = None
        self._pending_since = 0.0

    def due(self, now):
        return self._next_at is None or now >= self._next_at

    def update(self, small_rgb, now=None, coverage=(1.0, 1.0)):
        """Run the detector if due; returns True when ``crop_frac`` changed."""
        now = time.monotonic() if now is None else now
        if not self.due(now):
            return False
        self._next_at = now + self.interval
        return self.feed(detect_bars(small_rgb, max_frac=self.max_frac, coverage=coverage), now)

    def _snap(self, fracs):
        out = []
        for f, snaps in zip(fracs, self._snaps):
            best = min(snaps, key=lambda s: abs(s - f))
            if abs(best - f) <= self.snap_tol:
                f = best
            else:
                f = round(f / self.round_step) * self.round_step
            out.append(min(self.max_frac, max(0.0, f)))
        return tuple(out)

    def feed(self, detection, now):
        """Apply one detection result (fractions or None) taken at ``now``."""
        self.last_detection = detection
        if detection is None:
            self._pending = None
            return False
        cand = self._snap(detection)
        changed = False
        grown = tuple(min(c, d) for c, d in zip(self.crop_frac, cand))
        if grown != self.crop_frac:
            self.crop_frac = grown
            changed = True
        if any(d > c for c, d in zip(self.crop_frac, cand)):
            if self._pending is None or max(abs(p - d) for p, d in zip(self._pending, cand)) > self.tol:
                self._pending = cand
                self._pending_since = now
            elif now - self._pending_since >= self.stable_s - 1e-9:
                self.crop_frac = cand
                self._pending = None
                changed = True
        else:
            self._pending = None
        return changed
