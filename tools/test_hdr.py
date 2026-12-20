"""Checks for the HDR capture conversion (hdr.py).

Usage (from the repo root):

    python tools/test_hdr.py          # conversion math only (no screen needed)
    python tools/test_hdr.py --live   # also duplicates the real desktop as float16 and
                                      # compares it with the normal 8-bit capture

The conversion turns a float16 scRGB frame (what Windows hands out when HDR is
on) into sRGB: SDR white must come out white, mid grey must stay mid grey,
HDR highlights must keep their hue (no orange -> yellow), out-of-gamut and
NaN values must not leak, and it must stay fast at 4K. Exit code 0 when
everything passes.
"""

import colorsys
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import hdr  # noqa: E402

_failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        _failures.append(msg)


def solid(rgb_scrgb, h=216, w=384):
    frame = np.zeros((h, w, 4), dtype=np.float16)
    frame[..., :3] = np.array(rgb_scrgb, dtype=np.float32)
    frame[..., 3] = 1.0
    return frame


def hue_deg(rgb_u8):
    r, g, b = (c / 255.0 for c in rgb_u8)
    return colorsys.rgb_to_hsv(r, g, b)[0] * 360.0


def run_math_checks():
    print("conversion:")
    white_nits = 240.0
    conv = hdr.HdrConverter(white_nits)
    w = white_nits / hdr.SCRGB_NITS  # scRGB value of SDR white

    out = conv.convert(solid((w, w, w)))
    check(out.min() >= 248, f"SDR white -> white ({out[0, 0].tolist()})")
    out = conv.convert(solid((0.18 * w,) * 3))
    check(abs(int(out[0, 0, 0]) - 118) <= 2, f"18 % grey -> sRGB ~118 ({out[0, 0, 0]})")
    out = conv.convert(solid((0.0, 0.0, 0.0)))
    check(out.max() == 0, "black stays black")

    # SDR-range saturated color: same as plain sRGB encoding
    out = conv.convert(solid((0.5 * w, 0.1 * w, 0.02 * w)))
    expect = np.round(hdr._srgb_encode(np.array([0.5, 0.1, 0.02])) * 255)
    check(np.abs(out[0, 0].astype(int) - expect).max() <= 2, f"SDR color unchanged ({out[0, 0].tolist()} vs {expect.tolist()})")

    # HDR highlight 4x brighter than SDR white: orange must stay orange
    src = np.array([1.0, 0.35, 0.05]) * 4 * w
    out = conv.convert(solid(src))
    hue_in = hue_deg(np.round(hdr._srgb_encode(src / src.max()) * 255))
    check(abs(hue_deg(out[0, 0]) - hue_in) < 4, f"highlight keeps its hue ({hue_deg(out[0, 0]):.0f} vs {hue_in:.0f} deg)")
    check(out[0, 0, 0] >= 250 and out[0, 0, 1] < 200, f"highlight not clipped to yellow/white ({out[0, 0].tolist()})")

    out = conv.convert(solid((-0.2, 0.5 * w, float("nan"))))
    check(out[0, 0, 0] == 0 and out[0, 0, 2] == 0 and out[0, 0, 1] > 0, "negative / NaN channels -> 0")

    m = np.linspace(0, 50, 2001, dtype=np.float32)
    c = hdr.compress_highlights(m)
    check(bool(np.all(np.diff(c) >= -1e-6)) and c.max() <= 1.0, "highlight curve rises and stays <= 1")
    below = m <= hdr.KNEE
    check(bool(np.allclose(c[below], m[below])), "curve is the identity up to the knee")

    check(hdr.HdrConverter(None).sdr_white == hdr.DEFAULT_SDR_WHITE_NITS, "unknown SDR white -> default")
    for h, wd in ((1080, 1920), (1440, 2560), (2160, 3840)):
        shape = hdr.HdrConverter.output_shape(h, wd)
        out = conv.convert(solid((w, w, w), h, wd))
        check(out.shape[:2] == shape and 560 <= shape[1] <= 960, f"{wd}x{h} -> {shape[1]}x{shape[0]}")

    frame = (np.random.default_rng(1).random((2160, 3840, 4)) * 3 * w).astype(np.float16)
    conv.convert(frame)
    t0 = time.perf_counter()
    for _ in range(10):
        conv.convert(frame)
    ms = (time.perf_counter() - t0) * 100
    check(ms < 25, f"4K frame converted in {ms:.1f} ms")


def run_live_checks():
    print("live desktop (float16 duplication vs normal capture):")
    os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    from PyQt6.QtWidgets import QApplication, QWidget

    import capture

    app = QApplication.instance() or QApplication(sys.argv)
    win = QWidget()
    win.setGeometry(120, 120, 480, 360)
    win.show()

    def frame_of(cap):
        cap.open(0)
        try:
            for i in range(100):
                win.setStyleSheet(f"background-color: rgb(212, 96, {40 + i % 2});")
                app.processEvents()
                time.sleep(0.03)
                f = cap.grab(30)
                if f is not None and i > 5:
                    return np.array(f), cap.hdr
            return None, cap.hdr
        finally:
            cap.close()

    normal, _ = frame_of(capture.DxgiCapture())
    forced, is_hdr = frame_of(capture.DxgiCapture(force_hdr=True))
    check(normal is not None and forced is not None, "both captures delivered frames")
    if normal is None or forced is None:
        return
    check(is_hdr, "float16 path in use")
    k = hdr.sample_stride(normal.shape[1])
    a = normal[::k, ::k][: forced.shape[0], : forced.shape[1]].astype(int)
    diff = np.abs(a - forced.astype(int))
    check(diff.mean() < 1.5, f"same picture as the 8-bit capture (mean diff {diff.mean():.2f} / 255)")


def main():
    run_math_checks()
    if "--live" in sys.argv:
        run_live_checks()
    if _failures:
        print(f"\n{len(_failures)} check(s) FAILED")
        sys.exit(1)
    print("\nAll HDR checks passed")


if __name__ == "__main__":
    main()
