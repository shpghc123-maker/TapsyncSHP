"""Vectorized per-frame color computation for TapsyncSHP.

Pure functions (no Qt / tapo / mss), so they can be unit-tested and benchmarked
in isolation. The capture thread builds one ``SamplingPlan`` per frame size and
calls ``plan.compute(frame)`` for every captured frame.

Pipeline (one pass per frame):
    1. Area reduction (``downsample_area``: stride ``f`` + mean of ``f x f``
       blocks) of only the reduced cells the configured devices need, i.e. a
       ~120x67 grid for 1080p (~153x86 for 4K, factor chosen per frame size).
    2. ``rgb_to_hsv`` once over all those cells.
    3. Per-pixel features (unit hue vector of chromatic pixels, chromatic and
       bright counts) are summed across each border and ``np.add.reduceat``
       with precomputed segment bounds yields every strip segment at once.
       Median S/V per segment come from precomputed cell indices + one sort.

Statistics follow the original per-segment ``_seg_color`` (circular mean hue and
saturation of chromatic pixels, median value of bright pixels), with every hard
threshold replaced by a ramp so slow fades reach black, and gray turns into color,
without steps. The area reduction is what removes the single-pixel flicker.
"""

import time
from dataclasses import dataclass, replace

import numpy as np

DOWNSAMPLE = 4               # stride and block size; total reduction is DOWNSAMPLE**2 per axis
# The factor grows past DOWNSAMPLE until the reduced grid fits this cap: 1080p and
# 1440p use f=4 (120x67, 160x90); 4K uses f=5 (153x86 / 153x96 for 16:10), well
# under the ~240x135 ceiling.
MAX_REDUCED_W = 160
MAX_REDUCED_H = 100
EDGE_FRACTION = 0.10         # outer 10 % of the frame is the border region
DARK_THRESH = 40             # 0-255; pixels with max(R,G,B) <= this count as dark
# V of a region goes from the median of ALL its pixels (bright fraction <= MIN) to the
# median of its bright pixels (>= FULL) with a smoothstep, so fades have no step at DARK_THRESH.
MIN_BRIGHT_FRAC = 0.05
FULL_BRIGHT_FRAC = 0.30
DIM_BLACK, DIM_FULL = 4, 20  # 0-255; dim V fades to 0 between these (video black noise stays off)
MIN_ON_V = 0.5               # percent; a region below this is "off"
SEG_OVERLAP = 0.5            # each segment extends this fraction of its width over each neighbour
                             # (linear ramps; 0.5 = triangular weight, 0 = legacy hard bounds)
CHROMA_LO, CHROMA_HI = 0.02, 0.08   # max-min (0-1): gray below LO, fully chromatic above HI
CHROMA_FULL_FRAC = 0.25      # chromatic share of a region at which saturation reaches 100 %
DIM_WEIGHT = 0.03            # color vote of a dark pixel: decides only where nothing is bright
DIM_VOTE_LO, DIM_VOTE_HI = 24, 56   # 0-255; the color vote ramps from DIM_WEIGHT to 1 here
PRESENCE_DIM = 0.15          # spatial-blend weight of a segment without bright pixels
PRESENCE_V = 10.0            # percent; segments dimmer than this weigh less in the spatial blend
SAT_BOOST = 1.4
MEDIAN_MAX_CELLS = 2048      # cap on cells per border/center median (bulbs); segments use all cells
CENTER_EVERY = 3             # center region (bulbs on "all") uses every Nth reduced cell per axis
MIN_SAT = 1
MIN_BRIGHTNESS = 8
# Spatial interpolation: each "on" segment is mixed with its neighbours along the border
# using this kernel (odd length, symmetric). A single number a means [a, 1-2a, a]; 0 disables it.
SPATIAL_BLEND = (0.06, 0.24, 0.40, 0.24, 0.06)

# Optional spill of bright segments onto darker neighbours (1 and 2 segments away), see spread_light
SPREAD_TAPS = (0.35, 0.12)

OFF_STATE = (0, 1, 1, 0)

# Vertical columns: the picture split into this many equal vertical bands ("col1" = leftmost),
# for a strip laid out as vertical lines that zigzag down and up across a wall
COLUMN_COUNT = 12
COLUMN_EDGES = tuple(f"col{i}" for i in range(1, COLUMN_COUNT + 1))
# A column holds only 4-5 segments: the border filters above (blend radius 2, half-width
# overlap, spill, 0.5 s trails) would mix most of the column into every segment, so
# columns get their own, much lighter ones.
COLUMN_BLEND = 0.0           # spatial blend of column segments (side weight a -> [a, 1-2a, a]; 0 = off)
COLUMN_OVERLAP = 0.1         # window overlap of column segments (see segment_weights)
COLUMN_SPREAD = 0.0          # spill of column segments, as a multiplier of SPREAD_TAPS (0 = off)
COLUMN_TRAIL_S = 0.25        # longest trail (s) of a column segment (the sender caps trail_s with it)

# "Colores: Vivos": saturated, bright pixels weigh more in a region's hue and saturation,
# so a small vivid object is not washed out by the gray or dark picture around it
COLOR_NATURAL, COLOR_VIVID = "natural", "vivid"
COLOR_WEIGHTINGS = (COLOR_NATURAL, COLOR_VIVID)
DEFAULT_COLOR_WEIGHTING = COLOR_NATURAL
VIVID_GAIN = 8.0             # chromatic sums of a pixel are multiplied by 1 + VIVID_GAIN·(s·v)²


def normalize_color_weighting(value):
    value = str(value).strip().lower() if value is not None else ""
    return value if value in COLOR_WEIGHTINGS else DEFAULT_COLOR_WEIGHTING

_TWO_PI = 2.0 * np.pi
_EPS = 1e-6

# Feature channels summed per region: hue unit vector of chromatic pixels, chromatic
# weight, bright pixel count, weighted saturation, total color-vote weight.
_F_COS, _F_SIN, _F_C, _F_B, _F_S, _F_W = range(6)
_N_FEATURES = 6


@dataclass(frozen=True)
class DevicePlan:
    """Static per-device sampling plan, computed once before the loop starts.

    groups: tuple of (edge, seg_list, reverse) for strips with mappings, else None.
    """
    index: int
    total_segments: int
    groups: tuple | None
    bulb_edge: str


@dataclass(frozen=True)
class FrameColors:
    """Immutable result of one capture, ready to be turned into device commands.

    seg_colors[i]  -> tuple of total_segments (h, s, v, 0) for strip entry i,
                      or None if the entry is a bulb / nothing was sampled.
    bulb_colors[i] -> (hue, sat, bri) for bulb entry i, or None for strips.
    edge_hsv / center_hsv are whole-region colors (None = mostly dark); they are
    only computed when some device is a bulb (empty dict / None otherwise).
    """
    version: int
    captured_at: float
    edge_hsv: dict
    center_hsv: tuple | None
    edge_down_shapes: dict
    seg_colors: tuple
    bulb_colors: tuple
    # Per device: int array with the number of abrupt changes seen by each row (JumpTracker)
    jump_counts: tuple = ()
    cut_counts: tuple = ()   # per device: number of whole-scene cuts so far (JumpTracker)


# -----------------------------
# Pure building blocks
# -----------------------------

def downsample_area(rgb_u8, f=DOWNSAMPLE):
    """Stride ``f`` + mean of ``f x f`` blocks: reads 1/f² of the pixels but averages
    f² samples per output cell. Returns float32 0-255 of shape (H//f//f, W//f//f, C)."""
    rh, rw = _reduced_size(rgb_u8.shape[0], rgb_u8.shape[1], f)
    out = np.empty((rh, rw, rgb_u8.shape[2]), dtype=np.float32)
    downsample_area_into(rgb_u8, f, out, 0, 0)
    return out


def downsample_area_into(rgb_u8, f, out, r0, c0, every=1, reverse_channels=False):
    """Write into ``out`` (n_r, n_c, C) the reduced cells [r0::every][:n_r] x
    [c0::every][:n_c] of the full ``downsample_area`` grid, reading only their pixels."""
    # Equivalent to s = rgb_u8[::f, ::f]; s[:h, :w].reshape(h//f, f, w//f, f, c).mean((1, 3)),
    # but summing f² small strided views is ~5x faster than numpy's strided mean.
    n_r, n_c = out.shape[:2]
    if n_r == 0 or n_c == 0:
        return
    step = f * f
    pitch = step * every
    base = rgb_u8[r0 * step:, c0 * step:]
    acc = np.zeros((n_r, n_c, rgb_u8.shape[2]), dtype=np.uint16 if step <= 256 else np.uint32)
    for i in range(f):
        rows = base[f * i::pitch][:n_r]
        for j in range(f):
            acc += rows[:, f * j::pitch][:, :n_c]
    if reverse_channels:
        acc = acc[..., ::-1]
    np.multiply(acc, np.float32(1.0 / step), out=out, casting="unsafe")


def rgb_to_hsv(arr):
    """Vectorized RGB (0-255 float, shape (..., 3)) -> (h01, s01, v01), each shaped (...)."""
    # Planar channel ops: reductions over a size-3 last axis are ~15x slower in numpy.
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    maxc = np.maximum(np.maximum(r, g), b)
    delta = maxc - np.minimum(np.minimum(r, g), b)
    v = maxc * np.float32(1.0 / 255.0)
    s = delta / np.maximum(maxc, np.float32(_EPS))

    # Argmax masks (first channel on ties: R, then G, then B, like the original
    # if/elif). With k = argmax, the three HSV branches collapse into
    #   h6 = (c[k+1] - c[k+2]) / Δ + 2k:  k=0: (g-b)/Δ,  k=1: (b-r)/Δ + 2,  k=2: (r-g)/Δ + 4
    is_g = (g > r) & (g >= b)
    is_b = (b > r) & (b > g)
    gb = g - b
    num = gb + is_g * (b - r - gb) + is_b * (r - g - gb)
    h = num / np.maximum(delta, np.float32(_EPS)) + (is_g * np.float32(2) + is_b * np.float32(4))
    h *= np.float32(1.0 / 6.0)
    h += h < 0                      # only the R branch can be negative: wrap into [0, 1)
    h[delta <= 0] = 0.0
    return h, s, v


def smoothstep(x, lo, hi):
    """0 at ``lo``, 1 at ``hi``, smooth in between (array in, array out)."""
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def pixel_features(h, s, v, vivid=False):
    """(features (..., 6), bright mask): per-pixel accumulators
    [cos(2πh)·c, sin(2πh)·c, c, bright, s·c, w] with c = w · chroma ramp.

    ``vivid``: the chromatic accumulators (everything but bright and w) of each pixel
    are multiplied by 1 + VIVID_GAIN·(s·v)², so vivid pixels dominate hue and saturation."""
    f32 = np.float32
    bright = v > f32(DARK_THRESH / 255.0)
    vote = smoothstep(v, f32(DIM_VOTE_LO / 255.0), f32(DIM_VOTE_HI / 255.0))
    w = f32(DIM_WEIGHT) + f32(1.0 - DIM_WEIGHT) * vote
    sv = s * v
    c = w * smoothstep(sv, f32(CHROMA_LO), f32(CHROMA_HI))
    if vivid:
        c = c * (f32(1.0) + f32(VIVID_GAIN) * sv * sv)
    ang = h * f32(_TWO_PI)
    feats = np.empty(h.shape + (_N_FEATURES,), dtype=np.float32)
    feats[..., _F_COS] = np.cos(ang) * c
    feats[..., _F_SIN] = np.sin(ang) * c
    feats[..., _F_C] = c
    feats[..., _F_B] = bright
    feats[..., _F_S] = s * c
    feats[..., _F_W] = w
    return feats, bright


def sorted_median(sorted_rows, n):
    """Median of the first ``n[...]`` entries along the last axis of ``sorted_rows``
    (np.median semantics: mean of the two middle values for even counts; 0 for n == 0).
    ``n`` has the shape of ``sorted_rows`` without its last axis."""
    n = np.asarray(n, dtype=np.intp)
    last = sorted_rows.shape[-1] - 1
    lo = np.minimum(np.maximum(n - 1, 0) // 2, last)[..., None]
    hi = np.minimum(n // 2, last)[..., None]
    med = (np.take_along_axis(sorted_rows, lo, -1) + np.take_along_axis(sorted_rows, hi, -1))[..., 0] * 0.5
    return np.where(n > 0, med, 0.0)


def bright_gain(sums, counts):
    """(on, gain) per region: on at MIN_BRIGHT_FRAC bright pixels or more, gain is the
    smoothstep of the bright fraction from MIN_BRIGHT_FRAC (0) to FULL_BRIGHT_FRAC (1)."""
    frac = np.asarray(sums, dtype=np.float64)[:, _F_B] / np.maximum(np.asarray(counts, dtype=np.float64), _EPS)
    t = np.clip((frac - MIN_BRIGHT_FRAC) / (FULL_BRIGHT_FRAC - MIN_BRIGHT_FRAC), 0.0, 1.0)
    return frac >= MIN_BRIGHT_FRAC, t * t * (3.0 - 2.0 * t)


def finalize(sums, counts, med_all_v, med_bright_v):
    """Turn summed features (n, 6), cell counts and median V (0-1) into region colors.

    Returns (on, h_deg, s_pct, v_pct): bool mask and float arrays, each (n,). V moves
    from the median of all pixels to the median of the bright ones as the bright
    fraction grows; saturation (boosted x1.4) fades in with the chromatic share.
    ``counts`` may be weighted (float).
    """
    sums = np.asarray(sums, dtype=np.float64)
    med_all_v = np.asarray(med_all_v, dtype=np.float64)
    _, gain = bright_gain(sums, counts)
    dim = med_all_v * smoothstep(med_all_v, DIM_BLACK / 255.0, DIM_FULL / 255.0)
    v_pct = (gain * np.asarray(med_bright_v, dtype=np.float64) + (1.0 - gain) * dim) * 100.0
    c = sums[:, _F_C]
    colored = c > 1e-4
    h = (np.arctan2(sums[:, _F_SIN], sums[:, _F_COS]) / _TWO_PI) % 1.0
    s = np.minimum(1.0, sums[:, _F_S] / np.maximum(c, _EPS) * SAT_BOOST)
    s = s * smoothstep(c / np.maximum(sums[:, _F_W], _EPS), 0.0, CHROMA_FULL_FRAC)
    h_deg = np.where(colored, h * 360.0, 0.0)
    s_pct = np.where(colored, np.maximum(1.0, s * 100.0), 1.0)
    return v_pct >= MIN_ON_V, h_deg, s_pct, v_pct


def _kernel(spatial):
    """Tap tuple from a kernel sequence, or from a side weight a -> (a, 1-2a, a); () = disabled."""
    if np.ndim(spatial) == 0:
        a = float(spatial or 0.0)
        return (a, 1.0 - 2.0 * a, a) if a > 0 else ()
    taps = tuple(float(t) for t in spatial)
    return taps if len(taps) > 1 and len(taps) % 2 else ()


def spatial_blend(on, h_deg, s_pct, v_pct, spans, side, presence=None):
    """Blend each "on" segment with its neighbours; ``side`` is a kernel (odd-length
    sequence) or a single side weight meaning [side, 1-2·side, side].

    ``spans``: (offset, n) of each contiguous run of segments in screen order; runs
    never mix with each other and their ends replicate the edge value. Off segments
    stay off and do not contribute. Hue is averaged on the circle (weighted by
    kernel·saturation·brightness), saturation and brightness by kernel·brightness,
    so colors are never mixed in RGB. Returns new (h_deg, s_pct, v_pct) arrays.

    ``presence``: optional 0-1 factor contained in ``v_pct``. It replaces the binary
    on/off weight, so a segment that is fading in neither drags its neighbours down
    nor jumps to their brightness.
    """
    h_out, s_out, v_out = h_deg.copy(), s_pct.copy(), v_pct.copy()
    taps = _kernel(side)
    if not taps:
        return h_out, s_out, v_out
    radius = len(taps) // 2
    for off, n in spans:
        if n < 2:
            continue
        sl = slice(off, off + n)
        o = on[sl].astype(np.float64)
        if presence is not None:
            o = o * presence[sl]
        ang = h_deg[sl] * (_TWO_PI / 360.0)
        s = s_pct[sl]
        v_in = v_pct[sl]
        v = np.where(o > 0, v_in / np.maximum(o, _EPS), 0.0) if presence is not None else v_in
        wc = o * (s * v + _EPS)          # hue weight: chromatic strength of an on segment
        wv = o * (v + _EPS)              # sat weight
        acc_c = acc_s = acc_wc = acc_wv = acc_v = acc_o = 0.0
        for k, tap in zip(range(-radius, radius + 1), taps):
            idx = np.clip(np.arange(n) + k, 0, n - 1)
            acc_c = acc_c + tap * wc[idx] * np.cos(ang[idx]) + 1j * (tap * wc[idx] * np.sin(ang[idx]))
            acc_wc = acc_wc + tap * wc[idx]
            acc_s = acc_s + tap * wv[idx] * s[idx]
            acc_wv = acc_wv + tap * wv[idx]
            acc_v = acc_v + tap * o[idx] * v[idx]
            acc_o = acc_o + tap * o[idx]
        mix = on[sl] & (acc_wc > 0) & (acc_wv > 0) & (acc_o > 0)
        new_h = (np.arctan2(acc_c.imag, acc_c.real) / _TWO_PI) % 1.0 * 360.0
        h_out[sl] = np.where(mix & (np.abs(acc_c) > _EPS), new_h, h_out[sl])
        s_out[sl] = np.where(mix, acc_s / np.maximum(acc_wv, _EPS), s)
        v_mix = acc_v / np.maximum(acc_o, _EPS)
        v_out[sl] = np.where(mix, v_mix * o if presence is not None else v_mix, v_in)
    return h_out, s_out, v_out


def spread_light(h_deg, s_pct, v_pct, spans, taps):
    """Let bright segments spill onto darker neighbours (``taps[k]`` = share of the
    brightness that reaches k+1 segments away). Peaks keep their brightness, and colors
    move continuously from the segment's own to the spilled one as the spill exceeds it.
    Returns new (h_deg, s_pct, v_pct) arrays."""
    h_out, s_out, v_out = h_deg.copy(), s_pct.copy(), v_pct.copy()
    for off, n in spans:
        sl = slice(off, off + n)
        v, sat = v_pct[sl], s_pct[sl]
        ang = h_deg[sl] * (_TWO_PI / 360.0)
        x, y = sat * np.cos(ang), sat * np.sin(ang)
        spill, src = np.zeros(n), np.arange(n)
        for k, tap in enumerate(taps, 1):
            for shift in (-k, k):
                idx = np.arange(n) + shift
                cand = np.where((idx >= 0) & (idx < n), tap * v[np.clip(idx, 0, n - 1)], 0.0)
                better = cand > spill
                spill = np.where(better, cand, spill)
                src = np.where(better, np.clip(idx, 0, n - 1), src)
        extra = np.maximum(0.0, spill - v)
        total = v + extra
        hit = extra > 0
        mx = (x * v + x[src] * extra) / np.maximum(total, _EPS)
        my = (y * v + y[src] * extra) / np.maximum(total, _EPS)
        v_out[sl] = total
        h_out[sl] = np.where(hit, (np.arctan2(my, mx) / _TWO_PI) % 1.0 * 360.0, h_deg[sl])
        s_out[sl] = np.where(hit, np.hypot(mx, my), sat)
    return h_out, s_out, v_out


def segment_bounds(n, length, reverse):
    """Start indices (ascending) and widths of ``n`` segments along a border of
    ``length`` cells, plus the position in ``seg_list`` that each bound feeds.

    Replicates the original slicing: c0 = int(k/n·L), c1 = max(c0+1, int((k+1)/n·L)).
    ``np.add.reduceat`` returns a[i] when i == next index, i.e. the c0+1 case.
    """
    starts = np.array([int(k / n * length) for k in range(n)], dtype=np.intp)
    ends = np.append(starts[1:], length)
    sizes = np.maximum(ends - starts, 1)
    order = np.arange(n)[::-1] if reverse else np.arange(n)
    return starts, sizes, order


def segment_weights(n, length, overlap=SEG_OVERLAP):
    """(n, length) float32 sampling weights of ``n`` segments (screen order) over the
    cells of a border. ``overlap`` <= 0 gives the hard ``segment_bounds`` boxes; otherwise
    each segment ramps linearly over ``overlap`` of its width into each neighbour
    (0.5 = triangle reaching the neighbours' centres), so weights still sum to 1 per cell.
    """
    starts, sizes, _ = segment_bounds(n, length, False)
    box = np.zeros((n, length), dtype=np.float32)
    for k, (a, w) in enumerate(zip(starts, sizes)):
        box[k, a:a + w] = 1.0
    if overlap <= 0:
        return box
    width = length / n
    dist = np.abs((np.arange(length) + 0.5)[None, :] - ((np.arange(n) + 0.5) * width)[:, None])
    tri = np.clip((width * (0.5 + overlap) - dist) / (2.0 * overlap * width), 0.0, 1.0)
    empty = tri.sum(axis=1) <= 0          # segments narrower than a cell: keep the box
    return np.where(empty[:, None], box, tri).astype(np.float32)


# -----------------------------
# Precomputed plan
# -----------------------------

@dataclass(frozen=True)
class _Batch:
    """Regions whose medians are computed with one sort.

    cells:  (n, M) indices into the plan's compact cell buffer, padded with the
            sentinel index (one past the end) so ragged regions sort together.
    counts: (n,) number of real cells per region.
    """
    cells: np.ndarray
    counts: np.ndarray

    @classmethod
    def from_lists(cls, cell_lists, sentinel):
        width = max(len(c) for c in cell_lists)
        out = np.full((len(cell_lists), width), sentinel, dtype=np.intp)
        for i, c in enumerate(cell_lists):
            out[i, :len(c)] = c
        return cls(out, np.array([len(c) for c in cell_lists], dtype=np.intp))

    def medians(self, keys, n_qualifying=None):
        """keys: (2, N+1) [v_key, bright_v_key] with +inf for non-qualifying cells
        -> (2, n) [median v of all cells, median v of bright cells].
        ``n_qualifying`` (2, n) may be passed when already known (cells not subsetted)."""
        srt = np.sort(keys[:, self.cells], axis=-1)
        if n_qualifying is None:
            n_qualifying = (srt < np.inf).sum(axis=-1)
        return sorted_median(srt, n_qualifying)


@dataclass(frozen=True)
class _Tile:
    """A rectangle of the reduced grid (optionally only every Nth cell) that is
    actually computed, stored at ``offset`` in the plan's compact cell buffer."""
    r0: int
    c0: int
    n_r: int
    n_c: int
    every: int
    offset: int

    @property
    def size(self):
        return self.n_r * self.n_c

    def cells(self):
        """(n_r, n_c) flat indices of this tile's cells in the compact buffer."""
        return self.offset + np.arange(self.size, dtype=np.intp).reshape(self.n_r, self.n_c)

    def view(self, flat):
        """(n_r, n_c, ...) view of this tile inside a compact (N, ...) array."""
        return flat[self.offset:self.offset + self.size].reshape((self.n_r, self.n_c) + flat.shape[1:])


class SamplingPlan:
    """Everything that depends only on frame size + device config, built once.

    Rebuild (``matches(shape)`` is False) when the captured frame size changes.
    Only the reduced cells some region needs are computed (border bands used by
    strips, plus all borders and a sparse center when there are bulbs); they live
    in one compact buffer so HSV/features run once over exactly those cells.
    Per frame, every region is finalized in a single vectorized call.
    """

    EDGE_NAMES = ("bottom", "top", "left", "right")
    # Strips can also map a horizontal ("center") and a vertical ("vcenter") line through
    # the middle of the picture, and the vertical columns "col1".."col12" (each a full-height
    # band 1/COLUMN_COUNT of the width wide)
    STRIP_EDGES = EDGE_NAMES + ("center", "vcenter") + COLUMN_EDGES

    def __init__(self, frame_shape, device_plans, downsample=DOWNSAMPLE, spatial=SPATIAL_BLEND,
                 overlap=SEG_OVERLAP, spread=(), column_spatial=COLUMN_BLEND,
                 column_overlap=COLUMN_OVERLAP, column_spread=(), vivid=False):
        """``spatial`` / ``overlap`` / ``spread`` apply to the borders and center lines,
        ``column_*`` to the vertical columns (COLUMN_EDGES). ``vivid`` (also settable
        between frames) selects the "Vivos" pixel weighting."""
        self.spatial = _kernel(spatial)
        self.spread = tuple(t for t in spread if t > 0)
        self.column_spatial = _kernel(column_spatial)
        self.column_spread = tuple(t for t in column_spread if t > 0)
        self.vivid = bool(vivid)
        img_h, img_w = int(frame_shape[0]), int(frame_shape[1])
        self.frame_shape = (img_h, img_w)
        self.device_plans = tuple(device_plans)

        f = reduction_factor(img_h, img_w, downsample)
        self.factor = f
        rh, rw = _reduced_size(img_h, img_w, f)
        self.reduced_shape = (rh, rw)

        ep = max(1, int(rh * EDGE_FRACTION))
        ew = max(1, int(rw * EDGE_FRACTION))
        # edge -> (r0, c0, n_r, n_c, axis to collapse -> vector along the border)
        edge_rects = {
            "bottom": (rh - ep, 0, ep, rw, 0),
            "top":    (0, 0, ep, rw, 0),
            "left":   (0, 0, rh, ew, 1),
            "right":  (0, rw - ew, rh, ew, 1),
            "center": (max(0, (rh - ep) // 2), 0, ep, rw, 0),
            "vcenter": (0, max(0, (rw - ew) // 2), rh, ew, 1),
        }
        edge_len = {"bottom": rw, "top": rw, "left": rh, "right": rh, "center": rw, "vcenter": rh}
        for i, e in enumerate(COLUMN_EDGES):
            c0 = min(rw - 1, round(i * rw / COLUMN_COUNT))
            c1 = max(c0 + 1, round((i + 1) * rw / COLUMN_COUNT))
            edge_rects[e] = (0, c0, rh, c1 - c0, 1)
            edge_len[e] = rh
        self._edge_axis = {e: r[4] for e, r in edge_rects.items()}
        self.edge_down_shapes = {e: (r[2], r[3], 3) for e, r in edge_rects.items()}

        valid_groups = [
            [(edge, seg_list, reverse) for edge, seg_list, reverse in (plan.groups or ())
             if edge in edge_rects and seg_list]
            for plan in self.device_plans
        ]
        # Borders/center as whole regions are only needed by bulbs; strip-only setups skip them.
        self._need_whole = any(not p.groups for p in self.device_plans)
        used = {edge for groups in valid_groups for edge, _, _ in groups}
        self._edges_used = tuple(e for e in self.STRIP_EDGES
                                 if e in used or (self._need_whole and e in self.EDGE_NAMES))

        offset = 0
        self._tiles = {}
        for e in self._edges_used:
            r0, c0, n_r, n_c, _ = edge_rects[e]
            self._tiles[e] = _Tile(r0, c0, n_r, n_c, 1, offset)
            offset += n_r * n_c
        if self._need_whole:
            # Center at every 3rd cell: ~600 cells of 16 px each at 1080p (legacy [::40]
            # sampled ~850 single pixels), so bulbs cost 1/9 of the center's pixel reads.
            if rh - 2 * ep > 0 and rw - 2 * ew > 0:
                cr0, cc0, ch, cw = ep, ew, rh - 2 * ep, rw - 2 * ew
            else:
                cr0, cc0, ch, cw = 0, 0, rh, rw
            k = CENTER_EVERY
            self._tiles["_inner"] = _Tile(cr0, cc0, -(-ch // k), -(-cw // k), k, offset)
            offset += self._tiles["_inner"].size
        self._buf = np.zeros((offset, 3), dtype=np.float32)
        self._tile_bufs = [(t, t.view(self._buf)) for t in self._tiles.values()]
        sentinel = offset

        # Median batch for [bottom, top, left, right, center] (bulbs only). Sums use
        # every tile cell; medians use a uniform subset of at most ~MEDIAN_MAX_CELLS.
        self._whole = None
        whole_counts = []
        if self._need_whole:
            names = self.EDGE_NAMES + ("_inner",)
            self._whole = _Batch.from_lists([_median_subset(self._tiles[n].cells()) for n in names], sentinel)
            whole_counts = [self._tiles[n].size for n in names]

        # ... and one for every strip segment of every device (all cells), in reduceat order.
        self._groups = []            # (edge, weights (n, length)) per group, in concatenation order
        self._device_groups = []     # per device: None or [(offset, seg_ids), ...]
        self._spans = []             # (offset, n) of every run of segments, for spatial blending
        span_is_column = []
        seg_cells = []
        seg_counts = []              # weighted cell count of every segment
        for plan, groups in zip(self.device_plans, valid_groups):
            if not plan.groups:
                self._device_groups.append(None)
                continue
            entries = []
            for edge, seg_list, reverse in groups:
                is_column = edge in COLUMN_EDGES
                _, _, order = segment_bounds(len(seg_list), edge_len[edge], reverse)
                weights = segment_weights(len(seg_list), edge_len[edge],
                                          column_overlap if is_column else overlap)
                region = self._tiles[edge].cells()
                if self._edge_axis[edge] == 1:
                    region = region.T          # (perp, length) for every edge
                entries.append((len(seg_cells), tuple(seg_list[i] for i in order)))
                self._spans.append((len(seg_cells), len(seg_list)))
                span_is_column.append(is_column)
                # Medians use every cell under the segment's (overlapping) window, unweighted
                seg_cells += [region[:, row > 0].ravel() for row in weights]
                seg_counts += (weights.sum(axis=1) * region.shape[0]).tolist()
                self._groups.append((edge, weights))
            self._device_groups.append(entries)
        self._segs = _Batch.from_lists(seg_cells, sentinel) if seg_cells else None
        self._counts = np.array(whole_counts + seg_counts, dtype=np.float64)
        # Filters per kind of run: (spans, kernel) for the spatial blend, (spans, taps) for the spill
        line_spans = [sp for sp, col in zip(self._spans, span_is_column) if not col]
        column_spans = [sp for sp, col in zip(self._spans, span_is_column) if col]
        self._blend_sets = [(spans, k) for spans, k in ((line_spans, self.spatial),
                                                        (column_spans, self.column_spatial)) if spans and k]
        self._spread_sets = [(spans, t) for spans, t in ((line_spans, self.spread),
                                                         (column_spans, self.column_spread)) if spans and t]

    def matches(self, frame_shape):
        return (int(frame_shape[0]), int(frame_shape[1])) == self.frame_shape

    def reduce(self, frame_u8, bgr=False):
        """Full reduced float32 RGB grid (rh, rw, 3); for tools/tests (compute() only
        reduces the cells it needs). Accepts RGB/RGBA or BGR/BGRA input."""
        small = downsample_area(frame_u8[..., :3], self.factor)
        return small[..., ::-1] if bgr else small

    def compute(self, frame_u8, version=0, captured_at=0.0, bgr=False):
        """Full color pipeline for one captured frame -> FrameColors."""
        src = frame_u8[..., :3]
        for tile, out in self._tile_bufs:
            downsample_area_into(src, self.factor, out, tile.r0, tile.c0, tile.every, reverse_channels=bgr)
        h, s, v = rgb_to_hsv(self._buf)
        feats, bright = pixel_features(h, s, v, self.vivid)

        # Summed features for [4 borders, center (bulbs only)] + every strip segment.
        edge_vec = {e: self._tiles[e].view(feats).sum(axis=self._edge_axis[e]) for e in self._edges_used}
        parts = []
        if self._need_whole:
            parts += [np.stack([edge_vec[e].sum(axis=0) for e in self.EDGE_NAMES]),
                      self._tiles["_inner"].view(feats).sum(axis=(0, 1))[None, :]]
        parts += [weights @ edge_vec[e] for e, weights in self._groups]
        if not parts:
            return self._frame_colors(version, captured_at, {}, None, None)
        sums = np.concatenate(parts).astype(np.float64)
        nw = 5 if self._need_whole else 0

        # Median keys: non-qualifying cells (and the padding sentinel) sort last.
        inf = np.float32(np.inf)
        keys = np.full((2, s.size + 1), inf, dtype=np.float32)
        keys[0, :-1] = v
        keys[1, :-1] = np.where(bright, v, inf)
        meds = []
        if self._whole is not None:
            meds.append(self._whole.medians(keys))
        if self._segs is not None:
            meds.append(self._segs.medians(keys))
        med_all_v, med_bright_v = np.concatenate(meds, axis=1)

        on, h_deg, s_pct, v_pct = finalize(sums, self._counts, med_all_v, med_bright_v)
        # Whole regions (bulbs) keep the bright-fraction rule: mostly dark -> no color of their own
        on[:nw] = bright_gain(sums[:nw], self._counts[:nw])[0]
        if self._blend_sets:
            # Dim segments barely weigh, so a bright object keeps its brightness next to them
            gain = bright_gain(sums[nw:], self._counts[nw:])[1]
            presence = ((PRESENCE_DIM + (1.0 - PRESENCE_DIM) * gain)
                        * np.clip(v_pct[nw:] / PRESENCE_V, 0.0, 1.0))
            # Runs never mix, so each set only rewrites its own spans
            h_seg, s_seg, v_seg = h_deg[nw:], s_pct[nw:], v_pct[nw:]
            for spans, kernel in self._blend_sets:
                h_seg, s_seg, v_seg = spatial_blend(on[nw:], h_seg, s_seg, v_seg, spans, kernel, presence)
            h_deg, s_pct, v_pct = h_deg.copy(), s_pct.copy(), v_pct.copy()
            h_deg[nw:], s_pct[nw:], v_pct[nw:] = h_seg, s_seg, v_seg
        if self._spread_sets:
            h_seg, s_seg, v_seg = h_deg[nw:], s_pct[nw:], np.where(on[nw:], v_pct[nw:], 0.0)
            for spans, taps in self._spread_sets:
                h_seg, s_seg, v_seg = spread_light(h_seg, s_seg, v_seg, spans, taps)
            h_deg, s_pct, v_pct, on = h_deg.copy(), s_pct.copy(), v_pct.copy(), on.copy()
            h_deg[nw:], s_pct[nw:], v_pct[nw:], on[nw:] = h_seg, s_seg, v_seg, v_seg >= MIN_ON_V
        on = on.tolist()
        edge_hsv = {}
        center_color = None
        if nw:
            floats = list(zip(h_deg[:5].tolist(), s_pct[:5].tolist(), v_pct[:5].tolist()))
            edge_hsv = {e: (floats[i] if on[i] else None) for i, e in enumerate(self.EDGE_NAMES)}
            center_color = floats[4] if on[4] else None

        seg_states = None
        if self._segs is not None:
            states = zip(h_deg[nw:].astype(np.intp).tolist(),
                         # 0.1 resolution for the smoother and the gamma; the sender
                         # rounds to the integers the device takes
                         np.maximum(1.0, s_pct[nw:]).round(1).tolist(),
                         np.maximum(1.0, v_pct[nw:]).round(1).tolist(),
                         on[nw:])
            seg_states = [(hh, ss, vv, 0) if is_on else OFF_STATE for hh, ss, vv, is_on in states]
        return self._frame_colors(version, captured_at, edge_hsv, center_color, seg_states)

    def _frame_colors(self, version, captured_at, edge_hsv, center_color, seg_states):
        if center_color:
            hue, sat, bri = int(center_color[0]), int(center_color[1]), int(center_color[2])
        else:
            hue, sat, bri = 0, MIN_SAT, MIN_BRIGHTNESS

        seg_colors = []
        bulb_colors = []
        for plan, entries in zip(self.device_plans, self._device_groups):
            if plan.groups:
                seg_colors.append(_assemble_strip(plan.total_segments, entries, seg_states))
                bulb_colors.append(None)
                continue

            bulb_color = edge_hsv.get(plan.bulb_edge) if plan.bulb_edge != "all" else None
            if bulb_color:
                b = (int(bulb_color[0]),
                     max(MIN_SAT, int(bulb_color[1])),
                     max(MIN_BRIGHTNESS, int(bulb_color[2])))
            else:
                b = (hue, sat, bri)
            seg_colors.append(None)
            bulb_colors.append(b)

        return FrameColors(
            version=version,
            captured_at=captured_at,
            edge_hsv=edge_hsv,
            center_hsv=center_color,
            edge_down_shapes=self.edge_down_shapes,
            seg_colors=tuple(seg_colors),
            bulb_colors=tuple(bulb_colors),
        )


def _assemble_strip(total_segments, entries, seg_states):
    """Scatter computed segment states into the device's (h, s, v, 0) tuple."""
    if not entries:
        return None
    states = [OFF_STATE] * total_segments
    for offset, seg_ids in entries:
        for seg, state in zip(seg_ids, seg_states[offset:offset + len(seg_ids)]):
            if 0 <= seg < total_segments:
                states[seg] = state
    return tuple(states)


def _median_subset(region_cells):
    """Flat cell indices of a 2-D region, strided uniformly to <= ~MEDIAN_MAX_CELLS."""
    k = max(1, int(np.ceil(np.sqrt(region_cells.size / MEDIAN_MAX_CELLS))))
    return region_cells[::k, ::k].ravel()


def _reduced_size(img_h, img_w, f):
    return (-(-img_h // f)) // f, (-(-img_w // f)) // f


def factor_for_scaled(img_h, img_w, scale):
    """``downsample`` for a frame that comes already shrunk ``scale`` times (see gpu.py), so the
    cells cover about as much of the screen as those of the whole frame."""
    if scale <= 1:
        return DOWNSAMPLE
    return max(1, round(reduction_factor(img_h * scale, img_w * scale) / scale ** 0.5))


def reduction_factor(img_h, img_w, downsample=DOWNSAMPLE):
    """Area-reduction factor for a frame size: grows past ``downsample`` until the
    reduced grid fits MAX_REDUCED_W x MAX_REDUCED_H, keeping it >= 4 cells per axis."""
    f = max(1, int(downsample))
    while True:
        rh, rw = _reduced_size(img_h, img_w, f)
        if rw <= MAX_REDUCED_W and rh <= MAX_REDUCED_H:
            break
        f += 1
    while f > 1 and min(_reduced_size(img_h, img_w, f)) < 4:
        f -= 1
    return f


# -----------------------------
# Adaptive temporal smoothing (applied per device by the sender)
# -----------------------------

SMOOTHING_TAU = {"off": 0.0, "low": 0.10, "medium": 0.22, "high": 0.45}   # seconds
SMOOTHING_LEVELS = tuple(SMOOTHING_TAU)
DEFAULT_SMOOTHING = "medium"
SMOOTH_ERR_REF = 0.15        # an error this big halves the time constant (bounds the lag)
SMOOTH_MAX_DT = 0.35         # s; a longer pause does not turn the next small step into a jump
TRAIL_TAUS = 2.3             # ln(10): time constants in a fall to 10 %
TRAIL_DROP = 10.0            # percent; a local jump falling more than this leaves a trail
TRAIL_DONE = 2.0             # percent above the target at which a trail ends
SMOOTH_RESET_S = 1.0         # longer gaps between updates restart from the target
SMOOTH_SNAP = 0.5            # residual below this (deg / %) snaps to target: outputs are integers
GRAY_S, BLACK_V = 3.0, 1.0   # at or below these (percent) hue / hue+sat carry no information

JUMP_D = 0.12                # change between two captured frames that counts as abrupt ...
JUMP_REF_DT = 0.042          # ... for frames up to this far apart (24 fps); scaled beyond
JUMP_D_MAX = 0.35
JUMP_CUT_FRAC = 0.30         # more than this share of ALL rows jumping = scene cut: every row
                             # jumps (counting only lit rows, an object on black looks like a cut)
JUMP_SOFT_D = 0.05           # a smaller whole-scene change is also a cut when it comes out of
JUMP_SOFT_RATIO = 4.0        # nowhere: this many times the recent frame-to-frame change


def normalize_smoothing(level):
    level = str(level).strip().lower() if level is not None else ""
    return level if level in SMOOTHING_TAU else DEFAULT_SMOOTHING


def apply_gamma(v_pct, gamma):
    """Screen brightness (gamma-encoded percent) -> LED percent."""
    return 100.0 * (np.clip(v_pct, 0.0, 100.0) / 100.0) ** gamma


DARK_BOOST_MAX = 100
MIN_BRIGHTNESS_MAX = 60
MAX_BRIGHTNESS_MIN = 10     # lowest setting of "Brillo máximo"
FLOOR_RAMP = 1.5     # LED percent: the minimum brightness fades in over the lowest values
                     # (a dark video is ~5 % on the LEDs, so the ramp must stay well below)


def boost_dark(v_pct, amount):
    """"Realce de oscuros": lift dark values, leave bright ones (0 = unchanged, 100 = strongest).
    A power curve on the screen brightness: at 100, 5 % -> 37 % and 50 % -> 79 %."""
    amount = min(max(float(amount), 0.0), DARK_BOOST_MAX) / 100.0
    if amount <= 0.0:
        return np.asarray(v_pct, dtype=np.float64)
    return 100.0 * (np.clip(v_pct, 0.0, 100.0) / 100.0) ** (1.0 / (1.0 + 2.0 * amount))


def lift_floor(v_pct, floor, ceiling=100.0):
    """"Brillo mínimo" / "Brillo máximo": lit values are spread over [floor, ceiling] (LED
    percent), so dark scenes never get too dim nor bright ones too bright, without flattening
    either; true black stays black and reaches the floor over FLOOR_RAMP. The ceiling wins
    over a higher floor."""
    v = np.clip(np.asarray(v_pct, dtype=np.float64), 0.0, 100.0)
    ceiling = min(max(float(ceiling), float(MAX_BRIGHTNESS_MIN)), 100.0)
    floor = min(max(float(floor), 0.0), float(MIN_BRIGHTNESS_MAX), ceiling)
    if floor <= 0.0:
        return v * (ceiling / 100.0)
    ramp = np.clip(v / FLOOR_RAMP, 0.0, 1.0)
    ramp = ramp * ramp * (3.0 - 2.0 * ramp)
    return floor * ramp + (ceiling - floor) * v / 100.0


def hsv_distance(a, b):
    """Row distance (0-1) of HSV arrays (N, 3) in the HSV cone: hue counts as much as the
    color is saturated and bright, so dark or gray rows with noisy hues are not "far"."""
    def chroma(x):
        r = x[:, 1] * x[:, 2] * 1e-4
        ang = x[:, 0] * (_TWO_PI / 360.0)
        return r * np.cos(ang), r * np.sin(ang)

    (ax, ay), (bx, by) = chroma(a), chroma(b)
    return np.maximum(np.abs(a[:, 2] - b[:, 2]) / 100.0, 0.7 * np.hypot(ax - bx, ay - by))


def device_rows(colors, idx):
    """Colors of device ``idx`` as (values (N, 3) float32, off mask (N,)), or None."""
    states = colors.seg_colors[idx]
    if states is not None:
        arr = np.asarray(states, dtype=np.float32).reshape(len(states), -1)
        off = np.all(arr == np.asarray(OFF_STATE, dtype=np.float32), axis=1)
        return arr[:, :3], off
    bulb = colors.bulb_colors[idx]
    if bulb is None:
        return None
    return np.asarray([bulb], dtype=np.float32), np.zeros(1, dtype=bool)


FLASH_MARGIN = 15.0          # points (0-100) by which a frame must outshine the current one to be held
FLASH_WINDOW_S = 1.0         # recent frames the producer keeps for "Retener destellos"
# Median row distance (hsv_distance) under which the picture after some scene cuts counts as
# "back" to the one before them, i.e. the cuts were a flash. Looser than a cut (JUMP_D):
# the video keeps moving during the flash; a real cut is usually much further away.
FLASH_RETURN_D = 0.25


def _flash_score(vals, off):
    """(brightness, chroma) per row, in points 0-100 (off rows score 0)."""
    v = np.where(off, 0.0, vals[..., 2])
    return v, vals[..., 1] * v / 100.0


def _flash_color(vals, off):
    """(x, y, v) per row in points: chroma vector (s·v along the hue) and brightness."""
    v, c = _flash_score(vals, off)
    ang = vals[..., 0] * (_TWO_PI / 360.0)
    return c * np.cos(ang), c * np.sin(ang), v


def pick_flashes(current, history, shown=(), margin=FLASH_MARGIN):
    """"Retener destellos": per row, the most striking of the frames shown since the last send.

    ``current``: (vals (N, 3), off (N,)) of the newest frame; ``history``: list of such pairs
    for the frames in between. A row is held when some frame beats the current one by
    ``margin`` points in brightness or in saturation·brightness, and that frame's color is
    at least ``margin`` away from every pair in ``shown`` (what was last sent: a flash
    already on the device is not sent twice); it then takes the value of the frame that
    beats it most. Returns (vals, off, held mask); with nothing held the current arrays
    are returned unchanged.
    """
    vals, off = current
    held = np.zeros(len(off), dtype=bool)
    if not history:
        return vals, off, held
    hist_vals = np.stack([np.asarray(h[0], dtype=np.float64) for h in history])
    hist_off = np.stack([np.asarray(h[1], dtype=bool) for h in history])
    if hist_vals.shape[1:] != np.shape(vals):
        return vals, off, held
    hv, hc = _flash_score(hist_vals, hist_off)
    cv, cc = _flash_score(np.asarray(vals, dtype=np.float64), np.asarray(off, dtype=bool))
    gain = np.maximum(hv - cv, hc - cc)
    hx, hy, _ = _flash_color(hist_vals, hist_off)
    for ref in shown:
        if ref is None or np.shape(ref[0]) != np.shape(vals):
            continue
        ref_vals, ref_off = ref
        rx, ry, rv = _flash_color(np.asarray(ref_vals, dtype=np.float64), np.asarray(ref_off, dtype=bool))
        seen = np.maximum(np.abs(hv - rv), np.hypot(hx - rx, hy - ry)) < margin
        gain = np.where(seen, -np.inf, gain)
    best = np.argmax(gain, axis=0)
    rows = np.arange(len(off))
    held = gain[best, rows] >= margin
    if not held.any():
        return vals, off, held
    vals = np.array(vals, dtype=np.float64)
    off = np.array(off, dtype=bool)
    vals[held] = hist_vals[best[held], rows[held]]
    off[held] = hist_off[best[held], rows[held]]
    return vals, off, held


def same_scene(a, b, threshold=FLASH_RETURN_D):
    """True when two row sets (vals (N, 3), off (N,)) show the same picture: their median
    row distance (hsv_distance) is below ``threshold``. False if either is missing."""
    if a is None or b is None or np.shape(a[0]) != np.shape(b[0]):
        return False
    rows = []
    for vals, off in (a, b):
        r = np.array(vals, dtype=np.float64).reshape(-1, 3)
        r[np.asarray(off, dtype=bool), 2] = 0.0
        rows.append(r)
    return bool(np.median(hsv_distance(*rows)) < threshold)


class JumpTracker:
    """Finds abrupt changes (scene cuts, flashes) at the capture rate.

    The senders run at ~10 Hz, where one step of a 1 s fade looks as big as a cut. From
    one captured frame to the next they are far apart, so it is decided here and the
    result travels with the frame as per-row counters (a frame that is never sent still
    leaves its jump recorded).
    """

    def __init__(self):
        self._prev = {}      # device -> (N, 3) rows of the previous frame
        self._counts = {}    # device -> (N,) int counters
        self._cuts = {}      # device -> number of scene cuts
        self._level = {}     # device -> recent median frame-to-frame change
        self._last = None

    def update(self, colors):
        """Return ``colors`` with ``jump_counts`` and ``cut_counts`` filled in."""
        now = colors.captured_at
        dt = JUMP_REF_DT if self._last is None else max(0.0, now - self._last)
        self._last = now
        threshold = min(JUMP_D_MAX, JUMP_D * max(1.0, dt / JUMP_REF_DT))
        out = []
        for idx in range(len(colors.seg_colors)):
            rows = device_rows(colors, idx)
            if rows is None:
                out.append(None)
                continue
            cur = rows[0].astype(np.float64)
            cur[rows[1], 2] = 0.0
            prev = self._prev.get(idx)
            self._prev[idx] = cur
            if prev is None or prev.shape != cur.shape:
                self._counts[idx] = np.zeros(len(cur), dtype=np.int64)
                self._level[idx] = 0.0
            else:
                d = hsv_distance(prev, cur)
                jump = d >= threshold
                mid = float(np.median(d))
                level = self._level[idx]
                soft = mid >= JUMP_SOFT_D and mid > JUMP_SOFT_RATIO * level
                if soft or np.mean(jump) > JUMP_CUT_FRAC:
                    jump = np.ones(len(cur), dtype=bool)
                    self._cuts[idx] = self._cuts.get(idx, 0) + 1
                if mid > 0.002:      # repeated frames say nothing about the pace
                    self._level[idx] = 0.7 * level + 0.3 * mid
                if jump.any():
                    self._counts[idx] = self._counts[idx] + jump
            out.append(self._counts[idx])
        cuts = tuple(self._cuts.get(idx, 0) for idx in range(len(out)))
        return replace(colors, jump_counts=tuple(out), cut_counts=cuts)


class AdaptiveSmoother:
    """Low-pass over HSV rows ((N, 3): strip segments, (1, 3): bulb) in real time units.

        tau_row = tau / (1 + error / SMOOTH_ERR_REF)
        alpha   = 1 - exp(-dt / tau_row)
    The lag does not depend on the send rate and shrinks for big errors. Rows flagged in
    ``jump`` (scene cuts, see JumpTracker) go straight to the target, except that outside
    a scene cut a row that goes dark fades out over ``trail`` seconds keeping its color,
    so an object moving along the border overlaps with its previous position. Hue is blended
    along the shortest arc. Rows going off fade V to 0 keeping their hue/sat; rows coming
    on (from black or gray) take the target's hue. Sub-unit residuals snap to the target,
    and a gap longer than ``reset_s`` resets the state to it.

    After ``update``: ``off`` is the mask of rows that are really off (fade finished)
    and ``ramping`` tells whether some row is still moving towards its target.
    """

    def __init__(self, tau=SMOOTHING_TAU[DEFAULT_SMOOTHING], reset_s=SMOOTH_RESET_S, trail=0.0):
        self.tau = float(tau)
        # Seconds to fall to ~10 %; 0 = no trails. A number, or one value per row (N,)
        self.trail = trail
        self.reset_s = float(reset_s)
        self.reset()

    def reset(self):
        self._state = None
        self._last = None
        self._ramped = False
        self._trailing = None
        self.off = None
        self.ramping = False

    def update(self, target_hsv: np.ndarray, off=None, now=None, jump=None, cut=False,
               force=None) -> np.ndarray:
        """Advance one step towards ``target_hsv`` and return the smoothed (N, 3) float array.

        ``off``: optional bool mask (N,) of rows in the off state; defaults to v == 0.
        ``now``: optional timestamp (seconds, perf_counter clock) for testing.
        ``jump``: optional bool mask (N,) of rows that must reach the target at once.
        ``cut``: a scene cut happened: no row leaves a trail.
        ``force``: optional bool mask (N,) of rows set to the target exactly, trail or not
        (held flashes).
        """
        target = np.array(target_hsv, dtype=np.float64).reshape(-1, 3)
        off = target[:, 2] <= 0 if off is None else np.asarray(off, dtype=bool).reshape(-1)
        if now is None:
            now = time.perf_counter()
        target[off, 2] = 0.0

        ramp = False
        if (self._state is None or self._state.shape != target.shape
                or now - self._last > self.reset_s or self.tau <= 0.0):
            self._state = target
            self._trailing = np.zeros(len(target), dtype=bool)
        else:
            state = self._state.copy()
            jump = np.zeros(len(target), dtype=bool) if jump is None else np.asarray(jump, dtype=bool).reshape(-1)
            force = (np.zeros(len(target), dtype=bool) if force is None
                     else np.asarray(force, dtype=bool).reshape(-1))
            trail = np.broadcast_to(np.asarray(self.trail, dtype=np.float64), (len(target),))
            drop = state[:, 2] - target[:, 2]
            if cut or not np.any(trail > 0.0):
                trailing = np.zeros(len(target), dtype=bool)
            else:
                trailing = (((self._trailing & (drop > TRAIL_DONE)) | (jump & (drop > TRAIL_DROP)))
                            & (trail > 0.0) & ~force)
            # A trail keeps its color until it gets close to what is behind it
            keep = trailing & (drop > TRAIL_DROP)
            target[keep, :2] = state[keep, :2]
            # Hue (and sat) of a black or gray color is meaningless: never blend it
            target[off, :2] = state[off, :2]
            waking = (state[:, 2] <= BLACK_V) & ~off
            state[waking, :2] = target[waking, :2]
            gray = (state[:, 1] <= GRAY_S) & ~off
            state[gray, 0] = target[gray, 0]
            to_gray = (target[:, 1] <= GRAY_S) & ~off
            target[to_gray, 0] = state[to_gray, 0]

            dh = (target[:, 0] - state[:, 0] + 180.0) % 360.0 - 180.0   # shortest signed arc
            dsv = target[:, 1:3] - state[:, 1:3]
            dt = min(max(now - self._last, 0.0), SMOOTH_MAX_DT)
            tau = self.tau / (1.0 + hsv_distance(state, target) / SMOOTH_ERR_REF)
            tau = np.where(trailing, np.maximum(trail / TRAIL_TAUS, _EPS), tau)
            alpha = 1.0 - np.exp(-dt / tau)
            residual = np.maximum(np.abs(dh), np.abs(dsv).max(axis=1)) * (1.0 - alpha)
            snap = (residual < SMOOTH_SNAP) | (jump & ~trailing) | force
            self._trailing = trailing
            blended = np.empty_like(target)
            blended[:, 0] = (state[:, 0] + alpha * dh) % 360.0
            blended[:, 1:3] = state[:, 1:3] + alpha[:, None] * dsv
            self._state = np.where(snap[:, None], target, blended)
            ramp = bool(np.any(~snap))

        self.off = off & (self._state[:, 2] <= 0.0)
        # Also true on the update that ends a ramp, so its last step is not skipped
        self.ramping = ramp or self._ramped
        self._ramped = ramp
        self._last = now
        return self._state.copy()


# -----------------------------
# Soft mode: slow images that melt into each other
# -----------------------------

MODE_VIDEO, MODE_SOFT, MODE_MUSIC, MODE_XMAS = "video", "soft", "music", "xmas"
MODES = (MODE_VIDEO, MODE_SOFT, MODE_MUSIC, MODE_XMAS)
DEFAULT_MODE = MODE_VIDEO
SOFT_SNAP = 0.4      # percent; closer than this to the target counts as arrived


def normalize_mode(mode):
    mode = str(mode).strip().lower() if mode is not None else ""
    return mode if mode in MODES else DEFAULT_MODE


def blur_matrix(mapped, sigma):
    """(N, N) Gaussian mixing of neighbouring rows of one strip, normalized over the
    ``mapped`` rows (a uniform strip stays uniform). Works along the strip itself, so it
    also crosses the corners of the screen. Unmapped rows are left alone."""
    mapped = np.asarray(mapped, dtype=bool)
    n = len(mapped)
    if sigma <= 0 or not mapped.any():
        return np.eye(n)
    idx = np.arange(n)
    w = np.exp(-0.5 * ((idx[None, :] - idx[:, None]) / sigma) ** 2) * mapped[None, :]
    w = w / np.maximum(w.sum(axis=1, keepdims=True), _EPS)
    w[~mapped] = np.eye(n)[~mapped]
    return w


class SoftSmoother:
    """Slow, continuous blending of HSV rows for the soft mode.

    Works on the HSV cone (chroma vector + brightness), so colors mix like light instead
    of sweeping through the hues in between. Two cascaded low-pass filters of ``tau``
    seconds each start and end every change gently; nothing jumps, not even scene cuts.
    ``blur``: optional (N, N) matrix (``blur_matrix``) mixing neighbouring rows first.
    """

    def __init__(self, tau, blur=None, reset_s=SMOOTH_RESET_S):
        self.tau = float(tau)
        self.blur = blur
        self.reset_s = float(reset_s)
        self.reset()

    def reset(self):
        self._a = self._b = self._last = None
        self.off = None
        self.ramping = False

    def update(self, target_hsv, off=None, now=None):
        """One step towards the target -> smoothed (N, 3) HSV float array."""
        hsv = np.array(target_hsv, dtype=np.float64).reshape(-1, 3)
        if off is not None:
            hsv[np.asarray(off, dtype=bool).reshape(-1), 2] = 0.0
        if now is None:
            now = time.perf_counter()
        ang = hsv[:, 0] * (_TWO_PI / 360.0)
        chroma = hsv[:, 1] * hsv[:, 2] / 100.0
        target = np.stack([chroma * np.cos(ang), chroma * np.sin(ang), hsv[:, 2]], axis=1)
        if self.blur is not None and len(self.blur) == len(target):
            target = self.blur @ target

        if (self._a is None or self._a.shape != target.shape or self.tau <= 0.0
                or now - self._last > self.reset_s):
            self._a, self._b = target, target
            self.ramping = False
        else:
            # Exact response of the two-pole filter to a target held during dt
            x = min(max(now - self._last, 0.0), SMOOTH_MAX_DT) / self.tau
            decay = np.exp(-x)
            ea, eb = self._a - target, self._b - target
            self._a = target + decay * ea
            self._b = target + decay * (eb + x * ea)
            gap = max(np.abs(self._a - target).max(), np.abs(self._b - target).max())
            self.ramping = bool(gap > SOFT_SNAP)
            if not self.ramping:
                self._a, self._b = target, target
        self._last = now

        cx, cy, v = self._b[:, 0], self._b[:, 1], np.clip(self._b[:, 2], 0.0, 100.0)
        out = np.empty_like(self._b)
        out[:, 0] = (np.arctan2(cy, cx) / _TWO_PI) % 1.0 * 360.0
        out[:, 1] = np.clip(np.hypot(cx, cy) / np.maximum(v, _EPS) * 100.0, 0.0, 100.0)
        out[:, 2] = v
        self.off = v < MIN_ON_V
        return out
