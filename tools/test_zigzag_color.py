"""Checks for the 12-column zigzag layout: faithful colors per zone, "Colores: Vivos" and
"Retener destellos" (flashes shorter than a send must still reach the strip).

    python tools/test_zigzag_color.py

No hardware: a fake capture feeds synthetic pictures and a fake L930 records what it is
sent, taking 395 ms per write like the real one.
"""

import asyncio
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

import color  # noqa: E402

failures = []

W, H = 960, 540
SEND_S = 0.395
# The user's wall: (edge, first, last, reversed), in strip order
ZIGZAG = [("col12", 0, 4, False), ("col11", 5, 9, True), ("col10", 10, 13, False),
          ("col9", 14, 17, True), ("col8", 18, 21, False), ("col7", 22, 25, True),
          ("col6", 26, 29, False), ("col5", 30, 33, True), ("col4", 34, 37, False),
          ("col3", 38, 41, True), ("col2", 42, 45, False), ("col1", 46, 49, True)]
MAPPINGS = [{"start": a, "end": b, "edge": e, "reverse": r} for e, a, b, r in ZIGZAG]
PLAN = color.DevicePlan(0, 50, tuple((e, list(range(a, b + 1)), r) for e, a, b, r in ZIGZAG), "all")


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def zones():
    """[(segment, (y0, y1, x0, x1)), ...]: the picture area each segment shows."""
    out = []
    for edge, a, b, rev in ZIGZAG:
        col = int(edge[3:]) - 1
        x0, x1 = round(col * W / 12), round((col + 1) * W / 12)
        segs = list(range(a, b + 1))
        n = len(segs)
        if rev:
            segs = segs[::-1]
        for k, seg in enumerate(segs):       # k = 0 at the top
            out.append((seg, (round(k * H / n), round((k + 1) * H / n), x0, x1)))
    return sorted(out)


ZONES = zones()
# Neighbouring zones (in the strip and on the wall) get very different hues
ZONE_HUE = {seg: (seg * 137.5) % 360.0 for seg, _ in ZONES}


def hsv_rgb(h, s, v):
    """h in degrees, s/v 0-1 -> uint8 RGB."""
    c = v * s
    x = c * (1 - abs((h / 60.0) % 2 - 1))
    m = v - c
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][int(h // 60) % 6]
    return np.array([(r + m) * 255, (g + m) * 255, (b + m) * 255]).round().astype(np.uint8)


def scene(background=None, object_frac=1.0):
    """Every zone painted in its own color; with ``background`` (RGB), only a centered
    rectangle of ``object_frac`` of the zone is colored."""
    img = np.zeros((H, W, 3), np.uint8)
    if background is not None:
        img[:] = background
    for seg, (y0, y1, x0, x1) in ZONES:
        if object_frac >= 1.0:
            img[y0:y1, x0:x1] = hsv_rgb(ZONE_HUE[seg], 1.0, 1.0)
            continue
        side = np.sqrt(object_frac)
        hh, ww = (y1 - y0) * side, (x1 - x0) * side
        cy, cx = (y0 + y1) / 2, (x0 + x1) / 2
        img[round(cy - hh / 2):round(cy + hh / 2), round(cx - ww / 2):round(cx + ww / 2)] = \
            hsv_rgb(ZONE_HUE[seg], 1.0, 1.0)
    return img


def hue_errors(states):
    """Per segment: hue error (deg) against its zone's color."""
    err = []
    for seg, _ in ZONES:
        d = abs(states[seg][0] - ZONE_HUE[seg]) % 360.0
        err.append(min(d, 360.0 - d))
    return np.array(err)


# -----------------------------
# Fake device / capture around the real controller
# -----------------------------

class Dev:
    def __init__(self, sent):
        self.sent = sent

    async def on(self):
        pass

    off = refresh_session = on

    async def set_segment_effect(self, effect):
        self.sent.append((time.perf_counter(), [tuple(st[:3]) for st in effect.states]))
        await asyncio.sleep(SEND_S)


def run(frame_at, seconds, **tuning):
    """Run the app on a fake strip with the zigzag mapping; ``frame_at(t)`` gives the picture
    ``t`` seconds after the start. Returns (start time, [(send time, 50 states), ...])."""
    import engine
    import gui
    import settings

    sent = []

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return Dev(sent)

    t0 = [None]

    class Cap:
        name, fallback_reason, retry_dxgi = "gdi", None, False

        def grab(self, timeout_ms=0):
            now = time.perf_counter()
            if t0[0] is None:
                t0[0] = now
            return frame_at(now - t0[0])

        def close(self):
            pass

    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, **tuning}
    try:
        app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
        ctl = engine.AmbilightController()
        # The whole picture must reach the strip (auto black bars would crop dark edges)
        ctl.set_letterbox({"mode": settings.letterbox.MODE_OFF})
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all", "mappings": MAPPINGS}])
        time.sleep(seconds)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    return t0[0], sent


def app_plan(**kw):
    """The SamplingPlan the app builds with the default tuning."""
    return color.SamplingPlan((H, W, 3), [PLAN], spread=color.SPREAD_TAPS, **kw)


# Everything the columns had before 5.6 (the border filters)
OLD = {"column_spatial": color.SPATIAL_BLEND, "column_overlap": color.SEG_OVERLAP,
       "column_spread": color.SPREAD_TAPS}


def test_colors():
    print("Zigzag colors (12 columns, the user's mapping, 960x540):")
    img = scene()
    old = hue_errors(app_plan(**OLD).compute(img).seg_colors[0])
    print(f"       before 5.6: median error {np.median(old):.0f} deg, {np.mean(old > 30) * 100:.0f} % of zones > 30 deg")
    _, sent = run(lambda t: img, 2.0)
    states = sent[-1][1]
    err = hue_errors(states)
    check(np.median(err) <= 6 and not np.any(err > 30),
          f"every zone its own color: median error {np.median(err):.1f} deg, "
          f"{np.mean(err > 30) * 100:.0f} % of zones > 30 deg (<= 6 deg, 0 %)")
    check(min(st[1] for st in states) >= 95, "and fully saturated")

    for name, bg in (("dark", (12, 12, 12)), ("gray", (128, 128, 128))):
        img = scene(bg, 0.15)
        plan = app_plan()
        err = hue_errors(plan.compute(img).seg_colors[0])
        check(np.median(err) <= 5 and err.max() <= 15,
              f"vivid object (15 % of the zone) on {name}: median error {np.median(err):.1f} deg, "
              f"max {err.max():.0f} deg (<= 5 deg)")
        plan.vivid = True
        vivid = plan.compute(img).seg_colors[0]
        err_v = hue_errors(vivid)
        sat = np.mean([vivid[seg][1] for seg, _ in ZONES])
        check(np.median(err_v) <= 5, f"  with Vivos too: median error {np.median(err_v):.1f} deg")
        if name == "gray":
            plan.vivid = False
            natural = np.mean([st[1] for st in plan.compute(img).seg_colors[0]])
            check(sat >= 95, f"  Vivos on gray: saturation {sat:.0f} % (Natural {natural:.0f} %, needs >= 95 %)")

    # Through the app: the "color_weighting" setting reaches the capture thread
    img = scene((128, 128, 128), 0.15)
    _, sent = run(lambda t: img, 2.0, color_weighting="vivid")
    sat = np.mean([sent[-1][1][seg][1] for seg, _ in ZONES])
    check(sat >= 95, f"color_weighting \"vivid\" in the app: saturation {sat:.0f} %")


def test_borders_unchanged():
    print("Borders and center lines:")
    plans = [color.DevicePlan(0, 50, (("bottom", list(range(12)), False), ("right", list(range(12, 20)), True),
                                      ("top", list(range(20, 32)), False), ("left", list(range(32, 40)), True),
                                      ("center", list(range(40, 45)), False), ("vcenter", list(range(45, 50)), False)),
                              "all"),
             color.DevicePlan(1, 50, PLAN.groups, "all")]
    rng = np.random.default_rng(3)
    same = True
    for _ in range(6):
        img = np.kron(rng.integers(0, 255, (14, 25, 3)).astype(np.uint8), np.ones((40, 40, 1), np.uint8))[:H, :W]
        a = color.SamplingPlan((H, W, 3), plans, spread=color.SPREAD_TAPS).compute(img).seg_colors[0]
        b = color.SamplingPlan((H, W, 3), plans, spread=color.SPREAD_TAPS, **OLD).compute(img).seg_colors[0]
        c = color.SamplingPlan((H, W, 3), plans[:1], spread=color.SPREAD_TAPS).compute(img).seg_colors[0]
        same = same and a == b == c
    check(same, "the column filters do not touch the border segments")
    sm = color.AdaptiveSmoother(trail=np.array([0.5, 0.25, 0.0]))
    sm.update(np.array([[0, 100, 80]] * 3), now=0.0)
    v = sm.update(np.array([[0, 100, 0]] * 3), now=0.1, jump=np.ones(3, bool))[:, 2]
    check(v[0] > v[1] > v[2] == 0, f"a trail per row: 0.5 s / 0.25 s / off -> {v.round()}")


def flash_video(seed, seconds, with_flashes=True):
    """Moving gray background (the strip always has something to send) plus 120 ms
    saturated flashes in random zones at random moments. Returns (frame_at, flashes)."""
    rng = np.random.default_rng(seed)
    flashes = []
    t = 0.8
    while t < seconds - 1.5:
        seg, _ = ZONES[rng.integers(len(ZONES))]
        flashes.append((t, t + 0.12, seg, float(rng.uniform(0, 360))))
        t += rng.uniform(0.35, 0.8)
    if not with_flashes:
        flashes = []
    phase = rng.uniform(0, 2 * np.pi, 12)
    zone_box = dict(ZONES)
    colors = {f[2:]: hsv_rgb(f[3], 1.0, 1.0) for f in flashes}

    def frame_at(t):
        img = np.empty((H, W, 3), np.uint8)
        for col in range(12):
            level = 45 + 30 * np.sin(2 * np.pi * 0.7 * t + phase[col])
            img[:, round(col * W / 12):round((col + 1) * W / 12)] = int(level)
        for start, end, seg, hue in flashes:
            if start <= t < end:
                y0, y1, x0, x1 = zone_box[seg]
                img[y0:y1, x0:x1] = colors[(seg, hue)]
        return img

    return frame_at, flashes


def caught(t0, sent, flashes):
    """Share of the flashes that show up in some send (their color, clearly lit)."""
    hits = 0
    for start, end, seg, hue in flashes:
        for ts_, states in sent:
            if not (t0 + start <= ts_ <= t0 + end + 1.0):
                continue
            h, s, v = states[seg]
            d = abs(h - hue) % 360
            if min(d, 360 - d) <= 30 and s >= 60 and v >= 50:
                hits += 1
                break
    return hits / max(1, len(flashes))


def test_flashes():
    print("Retener destellos (120 ms flashes, fake strip taking 395 ms per write):")
    frame_at, flashes = flash_video(11, 16.0)
    t0, sent = run(frame_at, 16.0, hold_flashes=False)
    lost_before = 1 - caught(t0, sent, flashes)
    t0, sent = run(frame_at, 16.0)
    rate = caught(t0, sent, flashes)
    check(rate >= 0.95, f"{rate * 100:.0f} % of {len(flashes)} flashes reach the strip "
                        f"(without holding: {lost_before * 100:.0f} % lost)")
    rate_sends = len(sent) / 16.0
    check(rate_sends < 1.15 / SEND_S, f"no extra sends: {rate_sends:.2f} sends/s, the strip's pace")

    # Whole-screen flashes count as two scene cuts (on and off): still held
    base, _ = flash_video(5, 8.0, with_flashes=False)
    flash_color = hsv_rgb(300, 1.0, 1.0)
    starts = [1.0 + 1.1 * k for k in range(6)]

    def full_flash(t):
        return np.broadcast_to(flash_color, (H, W, 3)) if any(s <= t < s + 0.12 for s in starts) else base(t)

    t0, sent = run(full_flash, 8.5)
    rates = [caught(t0, sent, [(s, s + 0.12, seg, 300.0) for s in starts]) for seg, _ in ZONES]
    check(np.mean(rates) >= 0.95, f"whole-screen flashes: {np.mean(rates) * 100:.0f} % reach the strip")

    still = scene((30, 30, 30), 0.15)
    counts = {}
    for hold in (False, True):
        _, sent = run(lambda t: still, 5.0, hold_flashes=hold)
        counts[hold] = len(sent)
    check(counts[True] <= counts[False], f"still picture: {counts[True]} sends with holding, {counts[False]} without")

    # A scene cut must not be held back: the old scene (bright, its colors turning by 120 deg
    # every 150 ms so the strip is busy and every frame is new) is brighter than the new one
    # in every zone, yet the first send after the cut is all new
    bright = scene()
    blue = np.zeros((H, W, 3), np.uint8)
    blue[:] = hsv_rgb(230, 0.9, 0.35)
    cut_t = 3.0

    def cut_video(t):
        if t >= cut_t:
            return blue
        return np.roll(bright, int(t / 0.15) % 3, axis=2)

    old_rows = []
    for _ in range(3):      # the cut lands at different points of a send
        t0, sent = run(cut_video, cut_t + 1.5)
        after = [states for ts_, states in sent if ts_ >= t0 + cut_t + 0.05]
        if after:
            old_rows.append(sum(1 for h, s, v in after[0]
                                if s >= 60 and v >= 15 and min(abs(h - 230), 360 - abs(h - 230)) > 40))
        else:
            old_rows.append(-1)
    check(old_rows and max(old_rows) == 0 and min(old_rows) == 0,
          f"scene cut: rows of the old scene in the first send after it: {old_rows}")


def test_window():
    print("Window:")
    import engine
    import gui
    import settings

    path = os.path.join(tempfile.mkdtemp(), "cfg.json")
    with open(path, "w") as f:
        json.dump({"devices": [{"ip": "1.2.3.4", "type": "L930", "mappings": MAPPINGS}],
                   "tuning": {"mode": "video", "column_overlap": 9, "column_trail_s": -1}}, f)
    settings.CONFIG_FILE = path
    tuning = engine.load_tuning()
    check(tuning["hold_flashes"] is True and tuning["color_weighting"] == "natural",
          "defaults: Retener destellos on, Colores Natural")
    check(tuning["column_overlap"] == settings.COLUMN_OVERLAP_MAX and tuning["column_trail_s"] == color.COLUMN_TRAIL_S
          and tuning["column_blend"] == 0.0 and tuning["column_spread"] == 0.0,
          "column filters: defaults and limits")
    app = gui.QApplication.instance() or gui.QApplication([])
    ctl = engine.AmbilightController()
    win = gui.MainWindow(ctl, None)
    check(win.color_box.currentText() == "Natural" and win.hold_checkbox.isChecked()
          and win.hold_checkbox.text() == "Retener destellos", "the controls show the saved values")
    win.color_box.setCurrentIndex(1)
    win._on_color_activated(1)
    win.hold_checkbox.setChecked(False)
    app.processEvents()
    check(ctl.color_weighting == "vivid" and ctl.hold_flashes is False, "changing them acts at once")
    with open(path) as f:
        saved = json.load(f)["tuning"]
    check(saved.get("color_weighting") == "vivid" and saved.get("hold_flashes") is False, "and they are saved")
    win._on_mode_activated(gui.MODE_KEYS.index("soft"))
    check(not win.hold_checkbox.isEnabled() and win.color_box.isEnabled(), "Retener destellos only in the video mode")
    win._on_mode_activated(gui.MODE_KEYS.index("video"))
    ctl2 = engine.AmbilightController()
    check(ctl2.color_weighting == "vivid" and ctl2.hold_flashes is False, "reloaded on the next start")
    win.close()


if __name__ == "__main__":
    test_borders_unchanged()
    test_colors()
    test_flashes()
    test_window()
    print("\nAll zigzag color checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
