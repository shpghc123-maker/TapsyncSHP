"""Compare the legacy per-segment color code against color.SamplingPlan.

Usage (from the repo root, with the venv active):

    python tools/compare_color.py shot1.png shot2.png ...   # compare on screenshots
    python tools/compare_color.py --grab 3 --delay 5         # take 3 screenshots with mss
    python tools/compare_color.py --stats 5                  # live [stats] lines (capture+compute)
    python tools/compare_color.py --stats 5 --capture gdi    # same, forcing the GDI (mss) backend

With no PNGs, synthetic scenes (flat color, horizontal gradient, mixed) are used.
For each image it prints the max old-vs-new differences per segment, plus a
stability test: the same frame with +/-2 px shifts and sensor-like noise, reporting
the mean frame-to-frame jitter of every segment for both implementations.
"""

import argparse
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from color import MIN_BRIGHTNESS, MIN_SAT, DevicePlan, SamplingPlan  # noqa: E402

TOL_H, TOL_S, TOL_V = 5, 5, 5
HUE_MIN_SAT = 25   # hue is only meaningful (and compared) when both sides have s >= this
OFF = (0, 1, 1, 0)
MIN_WITHIN_FRAC = 0.90   # overall share of outputs within tolerance for exit code 0


# -----------------------------
# Legacy implementation (verbatim copy of the pre-03 TapoSync.py code)
# -----------------------------

DARK_THRESH = 40


def _seg_color(pixels):
    if len(pixels) == 0:
        return None
    brightness = pixels.max(axis=1)
    mask = brightness > DARK_THRESH
    bright_frac = mask.sum() / len(pixels)
    if bright_frac < 0.15:
        return None
    bright = pixels[mask] / 255.0
    maxc = bright.max(axis=1)
    minc = bright.min(axis=1)
    delta = maxc - minc
    v = maxc
    s = np.where(maxc > 0, delta / maxc, 0)
    colorful = delta > 0.05
    if colorful.sum() < 3:
        med_v = float(np.median(v))
        return 0, 1, med_v * 100
    r, g, b = bright[:, 0], bright[:, 1], bright[:, 2]
    h = np.zeros_like(maxc)
    mask_r = (maxc == r) & colorful
    mask_g = (maxc == g) & colorful & ~mask_r
    mask_b = colorful & ~mask_r & ~mask_g
    h[mask_r] = ((g[mask_r] - b[mask_r]) / delta[mask_r]) % 6
    h[mask_g] = (b[mask_g] - r[mask_g]) / delta[mask_g] + 2
    h[mask_b] = (r[mask_b] - g[mask_b]) / delta[mask_b] + 4
    h = h / 6.0
    h_colorful = h[colorful]
    hue_rad = h_colorful * 2 * np.pi
    med_h = (np.arctan2(np.sin(hue_rad).mean(), np.cos(hue_rad).mean()) / (2 * np.pi)) % 1.0
    med_s = float(np.median(s[colorful]))
    med_v = float(np.median(v))
    med_s = min(1.0, med_s * 1.4)
    return med_h * 360, med_s * 100, med_v * 100


def legacy_compute(rgb, plans, stride=16):
    img_h, img_w = rgb.shape[:2]
    edge_px = max(1, int(img_h * 0.10))
    edge_pw = max(1, int(img_w * 0.10))
    edge_borders = {
        "bottom": rgb[img_h - edge_px:, :],
        "top":    rgb[:edge_px, :],
        "left":   rgb[:, :edge_pw],
        "right":  rgb[:, img_w - edge_pw:],
    }
    edge_down = {e: border[::stride, ::stride] for e, border in edge_borders.items()}
    edge_hsv = {}
    for e, ds in edge_down.items():
        edge_hsv[e] = _seg_color(ds.reshape(-1, 3).astype(np.float32)) if ds.size else None
    center = rgb[edge_px:img_h - edge_px, edge_pw:img_w - edge_pw]
    cs = stride * 40 // 16
    center_color = _seg_color(center[::cs, ::cs].reshape(-1, 3).astype(np.float32))
    if center_color:
        hue, sat, bri = int(center_color[0]), int(center_color[1]), int(center_color[2])
    else:
        hue, sat, bri = 0, MIN_SAT, MIN_BRIGHTNESS
    seg_colors, bulb_colors = [], []
    for plan in plans:
        if plan.groups:
            seg_colors.append(_legacy_strip_states(edge_down, plan))
            bulb_colors.append(None)
            continue
        bc = edge_hsv.get(plan.bulb_edge) if plan.bulb_edge != "all" else None
        if bc:
            b = (int(bc[0]), max(MIN_SAT, int(bc[1])), max(MIN_BRIGHTNESS, int(bc[2])))
        else:
            b = (hue, sat, bri)
        seg_colors.append(None)
        bulb_colors.append(b)
    return seg_colors, bulb_colors


def _legacy_strip_states(edge_down, plan):
    seg_color = {}
    for edge, seg_list, reverse in plan.groups:
        ds = edge_down.get(edge)
        if ds is None or ds.size == 0:
            continue
        is_horiz = edge in ("top", "bottom")
        n = len(seg_list)
        edge_len = ds.shape[1] if is_horiz else ds.shape[0]
        for idx, seg_i in enumerate(seg_list):
            if reverse:
                frac0, frac1 = (n - 1 - idx) / n, (n - idx) / n
            else:
                frac0, frac1 = idx / n, (idx + 1) / n
            if is_horiz:
                c0 = int(frac0 * edge_len)
                c1 = max(c0 + 1, int(frac1 * edge_len))
                sl = ds[:, c0:c1]
            else:
                r0 = int(frac0 * edge_len)
                r1 = max(r0 + 1, int(frac1 * edge_len))
                sl = ds[r0:r1, :]
            flat = sl.reshape(-1, 3).astype(np.float32) if sl.size > 0 else np.empty((0, 3))
            color = _seg_color(flat)
            if color is None:
                seg_color[seg_i] = (0, 1, 1, 0)
            else:
                seg_color[seg_i] = (int(color[0]), max(1, int(color[1])), max(1, int(color[2])), 0)
    if not seg_color:
        return None
    return tuple(seg_color.get(s, (0, 1, 1, 0)) for s in range(plan.total_segments))


# -----------------------------
# Test setup
# -----------------------------

# A typical 50-segment strip around the screen (clockwise from bottom-left) + bulbs.
PLANS = [
    DevicePlan(0, 50, (
        ("left", list(range(8)), True),
        ("top", list(range(8, 25)), False),
        ("right", list(range(25, 33)), False),
        ("bottom", list(range(33, 50)), True),
    ), "all"),
    DevicePlan(1, 0, None, "all"),
    DevicePlan(2, 0, None, "bottom"),
    DevicePlan(3, 0, None, "top"),
    DevicePlan(4, 0, None, "left"),
    DevicePlan(5, 0, None, "right"),
]


_PLAN_CACHE = {}


def new_compute(rgb):
    key = rgb.shape[:2]
    if key not in _PLAN_CACHE:
        _PLAN_CACHE[key] = SamplingPlan(rgb.shape, PLANS, spatial=0.0)
    fc = _PLAN_CACHE[key].compute(rgb)
    return list(fc.seg_colors), list(fc.bulb_colors)


def load_image(path):
    from PyQt6.QtGui import QImage
    img = QImage(path)
    if img.isNull():
        raise SystemExit(f"Cannot read image: {path}")
    img = img.convertToFormat(QImage.Format.Format_RGB888)
    h, w, bpl = img.height(), img.width(), img.bytesPerLine()
    buf = np.frombuffer(img.constBits().asstring(h * bpl), dtype=np.uint8).reshape(h, bpl)
    return buf[:, :w * 3].reshape(h, w, 3).copy()


def synthetic_scenes(h=1080, w=1920):
    x = np.linspace(0, 1, w, dtype=np.float32)
    flat = np.empty((h, w, 3), np.uint8)
    flat[:] = (40, 120, 220)
    # Horizontal hue gradient (red -> yellow -> green -> cyan -> blue), full s/v
    hue = x * 240.0 / 60.0
    rgb = np.stack([np.clip(np.abs(hue - 3) - 1, 0, 1),
                    np.clip(2 - np.abs(hue - 2), 0, 1),
                    np.clip(2 - np.abs(hue - 4), 0, 1)], -1)
    grad = np.broadcast_to((rgb * 255).astype(np.uint8), (h, w, 3)).copy()
    rng = np.random.default_rng(3)
    mixed = np.zeros((h, w, 3), np.uint8)
    for _ in range(40):
        y0, x0 = rng.integers(0, h - 100), rng.integers(0, w - 100)
        mixed[y0:y0 + rng.integers(60, 400), x0:x0 + rng.integers(60, 600)] = rng.integers(0, 256, 3)
    mixed = np.clip(mixed + rng.normal(0, 6, mixed.shape), 0, 255).astype(np.uint8)
    return [("synthetic:flat", flat), ("synthetic:h-gradient", grad), ("synthetic:hard-edges-stress", mixed)]


# -----------------------------
# Comparison
# -----------------------------

def _hue_diff(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def _pairs(old, new):
    old_seg, old_bulb = old
    new_seg, new_bulb = new
    pairs = []
    for i, p in enumerate(PLANS):
        if p.groups:
            o, n = old_seg[i] or (), new_seg[i] or ()
            pairs += [(f"seg{k:02d}", a[:3], b[:3], a != OFF, b != OFF) for k, (a, b) in enumerate(zip(o, n))]
        else:
            pairs.append((f"bulb:{p.bulb_edge}", old_bulb[i], new_bulb[i], True, True))
    return pairs


def _diff_stats(pairs):
    """Max |diff| per channel, labels out of tolerance and on/off mismatches."""
    dh = ds = dv = 0
    onoff, over = [], []
    for label, a, b, a_on, b_on in pairs:
        if a_on != b_on:
            onoff.append(label)
            continue
        h = _hue_diff(a[0], b[0]) if min(a[1], b[1]) >= HUE_MIN_SAT else 0
        s, v = abs(a[1] - b[1]), abs(a[2] - b[2])
        dh, ds, dv = max(dh, h), max(ds, s), max(dv, v)
        if h > TOL_H or s > TOL_S or v > TOL_V:
            over.append(f"{label} old={a} new={b}")
    return (dh, ds, dv), over, onoff


def compare(name, rgb):
    """Print old-vs-new diffs; returns (within_tolerance, n_within, n_total)."""
    old = legacy_compute(rgb, PLANS)
    (dh, ds, dv), over, onoff = _diff_stats(_pairs(old, new_compute(rgb)))
    # Baseline: the legacy code at stride 16 vs itself at stride 4 = its own sampling error.
    (bh, bs, bv), b_over, b_onoff = _diff_stats(_pairs(old, legacy_compute(rgb, PLANS, stride=4)))
    total = len(_pairs(old, old))
    n_ok = total - len(over) - len(onoff)
    ok = n_ok == total
    print(f"\n== {name}  ({rgb.shape[1]}x{rgb.shape[0]})")
    print(f"   new vs old         : max diff hue={dh:.0f}deg sat={ds:.0f} val={dv:.0f}   "
          f"within tol {n_ok}/{total} ({100 * n_ok / total:.0f}%)  -> {'OK' if ok else 'OUT OF TOL'}")
    print(f"   old vs old(dense)  : max diff hue={bh:.0f}deg sat={bs:.0f} val={bv:.0f}   "
          f"within tol {total - len(b_over) - len(b_onoff)}/{total}  (legacy sampling noise)")
    if onoff:
        print(f"   on/off mismatch: {', '.join(onoff)}")
    for line in over[:6]:
        print(f"   over tol: {line}")
    if len(over) > 6:
        print(f"   ... {len(over) - 6} more")
    return ok, n_ok, total


def stability(name, rgb, frames=12, seed=0):
    """Jitter the frame slightly (+/-2 px shift + noise sigma=3) and measure per-segment spread."""
    rng = np.random.default_rng(seed)
    out = {"old": [], "new": []}
    for _ in range(frames):
        dy, dx = rng.integers(-2, 3, 2)
        f = np.roll(rgb, (dy, dx), axis=(0, 1)).astype(np.int16)
        f = np.clip(f + rng.normal(0, 3, f.shape), 0, 255).astype(np.uint8)
        out["old"].append(legacy_compute(f, PLANS)[0][0] or ())
        out["new"].append(new_compute(f)[0][0] or ())

    res = {}
    for k, seq in out.items():
        a = np.array(seq, dtype=np.float64)  # (frames, 50, 4)
        if a.size == 0:
            res[k] = (0, 0, 0)
            continue
        ang = np.deg2rad(a[..., 0])
        hue_spread = np.rad2deg(np.sqrt(-2 * np.log(np.clip(np.hypot(np.cos(ang).mean(0), np.sin(ang).mean(0)), 1e-9, 1))))
        colored = a[..., 1].min(0) >= HUE_MIN_SAT
        hs = float(hue_spread[colored].mean()) if colored.any() else 0.0
        res[k] = (hs, float(a[..., 1].std(0).mean()), float(a[..., 2].std(0).mean()))
    o, n = res["old"], res["new"]
    print(f"   stability (mean per-segment std over {frames} jittered frames): "
          f"old h={o[0]:.1f}deg s={o[1]:.1f} v={o[2]:.1f}  |  new h={n[0]:.1f}deg s={n[1]:.1f} v={n[2]:.1f}")


def acceptance_checks():
    scenes = dict(synthetic_scenes())
    seg = new_compute(scenes["synthetic:flat"])[0][0]
    flat_ok = len(set(seg)) == 1
    print(f"\n[check] flat color -> all 50 segments identical: {'OK' if flat_ok else 'FAIL'} {seg[0]}")

    seg = new_compute(scenes["synthetic:h-gradient"])[0][0]
    # bottom group is reversed (segments 49..33 run left->right)
    bottom = [seg[i][0] for i in range(49, 32, -1)]
    steps = np.diff(bottom)
    smooth = bool((steps >= 0).all()) and steps.max() <= 2 * 240 / 17
    print(f"[check] horizontal gradient -> bottom hue monotonic & smooth: {'OK' if smooth else 'FAIL'} "
          f"hues={bottom} max step={steps.max()}deg")
    return flat_ok and smooth


# -----------------------------
# Screen capture helpers
# -----------------------------

def grab(n, delay, monitor_index, out_dir):
    import mss
    import mss.tools
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    with getattr(mss, "MSS", mss.mss)() as sct:
        mon = sct.monitors[min(monitor_index + 1, len(sct.monitors) - 1)]
        for i in range(n):
            print(f"Capturing {i + 1}/{n} in {delay}s ... (switch to a movie/game)")
            time.sleep(delay)
            shot = sct.grab(mon)
            path = os.path.join(out_dir, f"capture_{time.strftime('%Y%m%d_%H%M%S')}_{i + 1}.png")
            mss.tools.to_png(shot.rgb, shot.size, output=path)
            paths.append(path)
            print(f"  saved {path}")
    return paths


def live_stats(lines, monitor_index, capture_mode="auto"):
    """Same capture+compute path as engine.AmbilightController._capture_loop, printing LoopStats lines."""
    import capture
    from engine import MAX_CAPTURE_FPS, LoopStats
    stats = LoopStats()
    perf = time.perf_counter
    min_period = 1.0 / MAX_CAPTURE_FPS
    sampling = None
    printed = 0
    cap = capture.create_capture(capture_mode, monitor_index)
    stats.set_backend(cap.name)
    if getattr(cap, "fallback_reason", None):
        print(f"(GDI fallback: {cap.fallback_reason})")
    try:
        while printed < lines:
            t_loop = perf()
            img = cap.grab()
            t_cap = perf()
            if img is None:
                stats.add_idle()
                time.sleep(max(0.001, min_period))
            else:
                if sampling is None or not sampling.matches(img.shape):
                    sampling = SamplingPlan(img.shape, PLANS, spatial=0.0)
                    print(f"(plan: {img.shape[1]}x{img.shape[0]} -> reduced {sampling.reduced_shape[1]}x"
                          f"{sampling.reduced_shape[0]}, factor {sampling.factor})")
                sampling.compute(img, 0, t_cap)
                t_comp = perf()
                stats.add_frame((t_cap - t_loop) * 1e3, (t_comp - t_cap) * 1e3, (t_comp - t_loop) * 1e3)
            line = stats.maybe_report()
            if line:
                print(line, flush=True)
                printed += 1
            remaining = min_period - (perf() - t_loop)
            if remaining > 0:
                time.sleep(remaining)
    finally:
        cap.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("images", nargs="*", help="PNG/JPG screenshots to compare")
    ap.add_argument("--grab", type=int, default=0, metavar="N", help="capture N screenshots with mss first")
    ap.add_argument("--delay", type=float, default=3.0, help="seconds before each --grab capture")
    ap.add_argument("--monitor", type=int, default=0, help="0-based physical monitor index")
    ap.add_argument("--out", default=os.path.join(ROOT, "tools", "captures"), help="folder for --grab PNGs")
    ap.add_argument("--stats", type=int, default=0, metavar="N", help="print N live [stats] lines and exit")
    ap.add_argument("--capture", choices=("auto", "dxgi", "gdi"), default="auto", help="capture backend for --stats")
    ap.add_argument("--no-synthetic", action="store_true", help="skip the synthetic scenes")
    args = ap.parse_args()

    if args.stats:
        live_stats(args.stats, args.monitor, args.capture)
        return 0

    images = list(args.images)
    if args.grab:
        images += grab(args.grab, args.delay, args.monitor, args.out)

    scenes = [] if args.no_synthetic else synthetic_scenes()
    scenes += [(os.path.basename(p), load_image(p)) for p in images]

    n_ok = n_total = 0
    for name, rgb in scenes:
        _, ok_i, tot_i = compare(name, rgb)
        n_ok, n_total = n_ok + ok_i, n_total + tot_i
        stability(name, rgb)
    checks_ok = acceptance_checks() if not args.no_synthetic else True
    frac = n_ok / n_total if n_total else 1.0
    print(f"\nRESULT: {n_ok}/{n_total} segments+bulbs within +/-{TOL_H}deg/+/-{TOL_S}/+/-{TOL_V} "
          f"({100 * frac:.1f}%, required >= {100 * MIN_WITHIN_FRAC:.0f}%); "
          f"acceptance checks {'OK' if checks_ok else 'FAIL'}")
    return 0 if checks_ok and frac >= MIN_WITHIN_FRAC else 1


if __name__ == "__main__":
    sys.exit(main())
