"""Synthetic checks for automatic black-bar detection (letterbox.detect_bars /
LetterboxTracker).

Usage (from the repo root):

    python tools/test_letterbox.py

Frames are generated at full resolution, area-reduced exactly like the capture
thread does, and fed to ``detect_bars``: letterbox 12.8 % (2.39:1) and 5.6 %
(2.00:1), pillarbox 12.5 % (4:3), each with and without white centered
subtitles inside the bottom bar, no bars, and an all-black frame (must be None).
Detected fractions must be within +/-1 % of the expected ones. A simulated
timeline then checks the tracker hysteresis. Exit code 0 when everything passes.
"""

import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import letterbox  # noqa: E402
from color import downsample_area, reduction_factor  # noqa: E402

TOL = 0.01
SIDES = ("top", "bottom", "left", "right")
_failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        _failures.append(msg)


def make_frame(w, h, bars=(0.0, 0.0, 0.0, 0.0), subtitles=None, seed=0, level=1.0):
    """RGB uint8 frame: colorful noisy picture inside ``bars`` (fractions), black outside.
    subtitles: list of (width_frac, y_frac) white text lines centered horizontally."""
    rng = np.random.default_rng(seed)
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    t, b, l, r = (round(f * n) for f, n in zip(bars, (h, h, w, w)))
    ah, aw = h - t - b, w - l - r
    yy, xx = np.mgrid[0:ah, 0:aw].astype(np.float32)
    pic = np.empty((ah, aw, 3), dtype=np.float32)
    pic[..., 0] = 60 + 180 * xx / max(1, aw - 1)
    pic[..., 1] = 50 + 170 * yy / max(1, ah - 1)
    pic[..., 2] = 140 + 60 * np.sin(xx / 37.0) * np.cos(yy / 23.0)
    pic += rng.normal(0, 8, pic.shape).astype(np.float32)
    frame[t:h - b, l:w - r] = np.clip(pic * level, 0, 255).astype(np.uint8)
    for width_frac, y_frac in subtitles or ():
        tw, th = int(width_frac * w), max(4, int(0.035 * h))
        x0, y0 = (w - tw) // 2, int(y_frac * h)
        glyphs = np.zeros((th, tw), dtype=bool)
        cw = max(6, th // 2)
        for cx in range(0, tw, cw):
            if rng.random() > 0.15:  # spaces between words
                glyphs[2:th - 2, cx + 1:cx + cw - 2] = True
        frame[y0:y0 + th, x0:x0 + tw][glyphs] = 235
    return frame


def reduce_like_producer(frame):
    h, w = frame.shape[:2]
    f = reduction_factor(h, w)
    small = downsample_area(frame, f)
    cell = f * f
    return small, (small.shape[0] * cell / h, small.shape[1] * cell / w)


def run_detector_cases():
    print("detect_bars:")
    lb239 = letterbox.bars_for_ratio(2.39, 1920, 1080)
    lb200 = letterbox.bars_for_ratio(2.0, 1920, 1080)
    pb43 = letterbox.bars_for_ratio(4 / 3, 1920, 1080)
    subs_bottom = [(0.30, 0.93)]
    subs_narrow = [(0.20, 0.90), (0.18, 0.94)]
    subs_inside = [(0.35, 0.80)]
    cases = [
        ("no bars 1080p", 1920, 1080, (0, 0, 0, 0), None),
        ("letterbox 12.8 % (2.39:1) 1080p", 1920, 1080, lb239, None),
        ("letterbox 12.8 % + 30 % wide subtitle in bar", 1920, 1080, lb239, subs_bottom),
        ("letterbox 12.8 % + 2-line subtitle in bar", 1920, 1080, lb239, subs_narrow),
        ("letterbox 12.8 % + subtitle inside picture", 1920, 1080, lb239, subs_inside),
        ("letterbox 5.6 % (2.00:1) 1080p", 1920, 1080, lb200, None),
        ("letterbox 5.6 % + subtitle in bar", 1920, 1080, lb200, [(0.30, 0.955)]),
        ("pillarbox 12.5 % (4:3) 1080p", 1920, 1080, pb43, None),
        ("pillarbox 12.5 % + subtitle", 1920, 1080, pb43, [(0.30, 0.90)]),
        ("letterbox 12.8 % 4K", 3840, 2160, letterbox.bars_for_ratio(2.39, 3840, 2160), subs_bottom),
        ("letterbox 2.39:1 on 16:10 1200p", 1920, 1200, letterbox.bars_for_ratio(2.39, 1920, 1200), None),
        ("pillarbox 4:3 1440p", 2560, 1440, letterbox.bars_for_ratio(4 / 3, 2560, 1440), subs_bottom),
    ]
    for i, (name, w, h, bars, subs) in enumerate(cases):
        small, cov = reduce_like_producer(make_frame(w, h, bars, subs, seed=i))
        got = letterbox.detect_bars(small, coverage=cov)
        if got is None:
            check(False, f"{name}: got None, expected {fmt(bars)}")
            continue
        err = max(abs(g - e) for g, e in zip(got, bars))
        check(err <= TOL, f"{name}: got {fmt(got)} expected {fmt(bars)} (max err {err * 100:.2f} %)")

    small, cov = reduce_like_producer(np.zeros((1080, 1920, 3), dtype=np.uint8))
    check(letterbox.detect_bars(small, coverage=cov) is None, "all-black frame -> None")
    dark = np.full((1080, 1920, 3), 10, dtype=np.uint8)
    small, cov = reduce_like_producer(dark)
    check(letterbox.detect_bars(small, coverage=cov) is None, "near-black (10/255) frame -> None")

    # Timing on the reduced grid (the detector itself, not the reduction)
    small, cov = reduce_like_producer(make_frame(1920, 1080, lb239, subs_bottom))
    n = 2000
    t0 = time.perf_counter()
    for _ in range(n):
        letterbox.detect_bars(small, coverage=cov)
    per = (time.perf_counter() - t0) / n * 1000
    note = "" if per < 0.2 else "  (WARNING: target < 0.2 ms)"
    print(f"  info detect_bars on {small.shape[1]}x{small.shape[0]}: {per:.3f} ms{note}")


def fmt(fracs):
    return "(" + ", ".join(f"{f * 100:.1f}" for f in fracs) + ") %"


def run_tracker_timeline():
    print("LetterboxTracker (simulated 1080p timeline, detector every 250 ms):")
    w, h = 1920, 1080
    lb239 = letterbox.bars_for_ratio(2.39, w, h)
    frames = {
        "desktop": reduce_like_producer(make_frame(w, h, seed=1)),
        "movie": reduce_like_producer(make_frame(w, h, lb239, seed=2)),
        "movie_subs": reduce_like_producer(make_frame(w, h, lb239, [(0.32, 0.93)], seed=3)),
        "black": reduce_like_producer(np.zeros((h, w, 3), dtype=np.uint8)),
        # Dark scene: only a central band of the picture stays visible
        "dark_scene": reduce_like_producer(make_frame(w, h, (0.30, 0.30, 0.0, 0.0), seed=4)),
        "fade_mid": reduce_like_producer(make_frame(w, h, lb239, seed=5, level=0.25)),
    }
    tr = letterbox.LetterboxTracker(w, h)
    clock = [0.0]

    def play(name, seconds, step=1 / 30):
        """Feed ``seconds`` of frames; returns the times at which the crop changed."""
        changes = []
        end = clock[0] + seconds
        small, cov = frames[name]
        while clock[0] < end - 1e-9:
            if tr.update(small, clock[0], cov):
                changes.append((round(clock[0], 3), tr.crop_frac))
            clock[0] = round(clock[0] + step, 6)
        return changes

    play("desktop", 1.0)
    check(tr.crop_frac == (0, 0, 0, 0), "desktop: no crop")

    t_start = clock[0]
    changes = play("movie", 3.0)
    applied_at = round(changes[0][0] - t_start, 3) if changes else None
    check(applied_at is not None and applied_at <= 2.0,
          f"2.39:1 trailer: crop applied after {applied_at} s (<= 2 s)")
    check(tr.crop_frac == (lb239[0], lb239[1], 0.0, 0.0),
          f"2.39:1 trailer: snapped exactly to preset {fmt(tr.crop_frac)}")
    label = letterbox.describe(letterbox.crop_fracs(letterbox.crop_px(tr.crop_frac, w, h), w, h),
                               letterbox.MODE_AUTO, (w, h))
    check(label.startswith("Barras negras (auto): 12.8 %") and "2.39:1" in label, f"label: {label!r}")

    before = tr.crop_frac
    changes = play("movie_subs", 3.0)
    check(not changes and tr.crop_frac == before, "subtitles in the bottom bar: crop unchanged")

    changes = play("fade_mid", 0.5) + play("black", 3.0) + play("fade_mid", 0.5) + play("movie", 1.0)
    check(not changes and tr.crop_frac == before, "3 s fade to black: crop unchanged")

    changes = play("dark_scene", 1.2) + play("movie", 1.0)
    check(tr.crop_frac == before, "1.2 s dark scene (bigger apparent bars): crop unchanged")

    t_start = clock[0]
    changes = play("desktop", 1.0)
    back_at = round(changes[0][0] - t_start, 3) if changes else None
    check(back_at is not None and back_at < 0.5 and tr.crop_frac == (0, 0, 0, 0),
          f"back to desktop: crop 0 % after {back_at} s (< 0.5 s)")

    changes = play("black", 2.0)
    check(not changes and tr.crop_frac == (0, 0, 0, 0), "black screen keeps the previous crop")


def main():
    # Status labels contain arrows (↕ ↔) that cp1252 consoles cannot print
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    run_detector_cases()
    run_tracker_timeline()
    if _failures:
        print(f"\n{len(_failures)} check(s) FAILED")
        return 1
    print("\nAll letterbox checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
