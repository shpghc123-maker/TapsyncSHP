"""Checks for fades, cuts and the sender (no hardware, no screen).

    python tools/test_smoothing.py
"""

import asyncio
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

import color  # noqa: E402
import engine  # noqa: E402
import gui  # noqa: E402
import settings  # noqa: E402

H, W, HZ = 360, 640, 10
PLAN = color.DevicePlan(0, 50, (("bottom", list(range(50)), False),), "all")
failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def flat(r, g=None, b=None):
    img = np.empty((H, W, 3), dtype=np.uint8)
    img[:] = (r, r if g is None else g, r if b is None else b)
    return img


def simulate(video, seconds, level="medium"):
    """24 fps video through the pipeline and a 10 Hz sender -> V of segment 20 per send."""
    plan, tracker = color.SamplingPlan((H, W, 3), [PLAN]), color.JumpTracker()
    sm, out, seen, nxt = color.AdaptiveSmoother(color.SMOOTHING_TAU[level]), [], None, 0.03
    for k in range(int(seconds * 24)):
        colors = tracker.update(plan.compute(video(k / 24), k, 100 + k / 24))
        while nxt < (k + 1) / 24:
            vals, off = color.device_rows(colors, 0)
            jump = None if seen is None else colors.jump_counts[0] != seen
            seen = colors.jump_counts[0]
            out.append(float(sm.update(vals, off, now=100 + nxt, jump=jump)[20, 2]))
            nxt += 1 / HZ
    return np.array(out)


def test_color():
    print("Color thresholds:")
    plan = color.SamplingPlan((H, W, 3), [PLAN])
    v = np.array([0.0 if c == color.OFF_STATE else c[2]
                  for c in (plan.compute(flat(g)).seg_colors[0][20] for g in range(80, -1, -1))])
    check(np.abs(np.diff(v)).max() < 2.0 and v[-1] == 0, "fade to black has no brightness step")
    s = np.array([plan.compute(flat(60, 60 - d, 60 - d)).seg_colors[0][20][1] for d in range(21)])
    check(np.abs(np.diff(s)).max() < 10.0, f"gray to color has no saturation step (max {np.abs(np.diff(s)).max():.1f})")
    img = flat(30)
    img[-60:, 200:420] = (255, 200, 120)
    check(plan.compute(img).seg_colors[0][24][2] >= 95, "bright object on dark background keeps its brightness")


def test_smoothing():
    print("Smoothing (24 fps video, 10 Hz sender):")
    for secs in (1.0, 3.0):
        v = simulate(lambda t, secs=secs: flat(int(130 * (1 - min(max(t - 0.5, 0) / secs, 1)))), secs + 2)
        check(v[-1] == 0 and np.abs(np.diff(v)).max() <= 60 / (secs * HZ) + 2,
              f"{secs:.0f} s fade: steps <= {np.abs(np.diff(v)).max():.1f}, reaches black")
    for a, b in ((60, 200), (25, 55), (180, 0), (0, 180)):
        v = simulate(lambda t, a=a, b=b: flat(a if t < 1 else b), 2.0)
        goal = v[-1]
        check(abs(v[10] - goal) < 1.5, f"cut {a}->{b} lands in one send")
    off = simulate(lambda t: flat(int(130 * (1 - min(t, 1)))), 2, "off")
    med = simulate(lambda t: flat(int(130 * (1 - min(t, 1)))), 2, "medium")
    check(np.abs(off - med).max() > 2, "medium differs from off in a fade")


def test_motion():
    print("Motion is not a cut:")
    for bg in (0, 30):
        plan, tracker = color.SamplingPlan((H, W, 3), [PLAN]), color.JumpTracker()
        for k in range(90):
            img = flat(bg)
            x = int(k / 30 * 160) % (W - 70)
            img[H - 70:H, x:x + 70] = (255, 60, 60)
            colors = tracker.update(plan.compute(img, k, 100 + k / 30))
        check(colors.cut_counts[0] == 0, f"square moving over background {bg}: {colors.cut_counts[0]} cuts")
        check(colors.jump_counts[0].max() > 0, "  ...but its segments still react at once")
        colors = tracker.update(plan.compute(flat(200), 91, 103.1))
        check(colors.cut_counts[0] == 1, "  ...and a real cut after it is detected")


def moving_square(trail, spread):
    """V of every segment per 4 Hz send, with a square moving along a black bottom border."""
    plan = color.SamplingPlan((H, W, 3), [PLAN], spread=spread)
    tracker, sm, out, seen, nxt = color.JumpTracker(), color.AdaptiveSmoother(trail=trail), [], None, 0.03
    for k in range(90):
        img = flat(0)
        x = int(k / 30 * 160) % (W - 70)
        img[H - 70:H, x:x + 70] = (255, 60, 60)
        colors = tracker.update(plan.compute(img, k, 100 + k / 30))
        while nxt < (k + 1) / 30:
            vals, off = color.device_rows(colors, 0)
            jump = None if seen is None else colors.jump_counts[0] != seen
            seen = colors.jump_counts[0]
            v = sm.update(vals, off, now=100 + nxt, jump=jump)
            out.append(np.where(sm.off, 0.0, v[:, 2]))
            nxt += 0.262
    return np.array(out[2:])


def test_trail():
    print("Trail and spread:")
    plain, soft = moving_square(0.0, ()), moving_square(0.5, color.SPREAD_TAPS)
    fall = [np.max(-np.diff(x, axis=0)) for x in (plain, soft)]
    check(fall[1] < fall[0] * 0.8, f"biggest drop of a segment per send: {fall[0]:.0f} -> {fall[1]:.0f}")
    check(soft.max(axis=1).min() >= 95, "the object keeps its brightness")
    sm = color.AdaptiveSmoother(trail=0.5)
    on, dark = np.tile([0.0, 90.0, 80.0], (4, 1)), np.tile([0.0, 1.0, 1.0], (4, 1))
    off, yes = np.ones(4, dtype=bool), np.ones(4, dtype=bool)
    sm.update(on, ~off, now=0.0)
    v = sm.update(dark, off, now=0.26, jump=yes)
    check(10 < v[0, 2] < 40 and v[0, 1] > 80, f"trail fades keeping its color ({v[0].round()})")
    for k in range(2, 12):
        v = sm.update(dark, off, now=0.26 * k)
    check(sm.off.all(), "trail reaches black")
    v = sm.update(on, ~off, now=3.0, jump=yes)
    check(v[0, 2] == 80, "lighting up is immediate")
    v = sm.update(dark, off, now=3.2, jump=yes, cut=True)
    check(sm.off.all(), "a scene cut leaves no trail")
    plan = color.SamplingPlan((H, W, 3), [PLAN], spread=color.SPREAD_TAPS)
    v = [x[2] for x in plan.compute(flat(90)).seg_colors[0]]
    check(max(v) - min(v) < 0.2 and abs(v[0] - 35.3) < 0.2, "spread does not change a uniform image")
    check(all(x == color.OFF_STATE for x in plan.compute(flat(0)).seg_colors[0]), "spread keeps black black")


def test_soft():
    print("Soft mode:")
    n, dt, yes = 50, 0.27, np.ones(50, dtype=bool)
    rows = lambda h, sat, v: np.tile([float(h), float(sat), float(v)], (n, 1))
    sm = color.SoftSmoother(0.8)
    sm.update(rows(0, 100, 80), now=0.0)
    path = np.array([sm.update(rows(240, 100, 80), now=dt * k)[0] for k in range(1, 40)])
    hues = [h for h, sat, _ in path if sat > 5]
    check(all(h <= 1 or h >= 239 for h in hues), "red to blue mixes through purple/violet, never green")
    check(abs(path[-1, 0] - 240) < 1 and path[-1, 1] > 99, "...and arrives at the exact color")
    sm.reset()
    sm.update(rows(30, 80, 0), off=yes, now=0.0)
    v = np.array([sm.update(rows(30, 80, 100), now=dt * k)[0, 2] for k in range(1, 40)])
    steps = np.diff(np.r_[0, v])
    check(steps.max() < 15 and steps.min() > -1e-9, f"full cut becomes a fade, biggest step {steps.max():.0f} per send")
    check(v[-1] == 100 and not sm.ramping, "...and finishes")
    check(steps[0] < steps.max() * 0.6, "...starting gently")
    v = np.array([sm.update(rows(30, 80, 100), off=yes, now=dt * (40 + k))[0, 2] for k in range(40)])
    check(sm.off.all() and v[-1] == 0, "fades down to off")

    mapped = np.zeros(n, dtype=bool)
    mapped[:43] = True
    blur = color.blur_matrix(mapped, 1.5)
    sm = color.SoftSmoother(0.8, blur)
    flat_rows = rows(200, 50, 60)
    flat_rows[43:, 2] = 0
    out = sm.update(flat_rows, off=~mapped, now=0.0)
    check(np.ptp(out[:43, 2]) < 1e-6 and sm.off[43:].all(), "blur keeps a uniform strip uniform, unmapped rows off")
    one = rows(0, 100, 0)
    one[10, 2] = 100
    sm.reset()
    out = sm.update(one, now=0.0)
    check(out[10, 2] > out[11, 2] > out[12, 2] > 3, "light spreads to the neighbours (across corners too)")

    plan = color.SamplingPlan((H, W, 3), [PLAN])
    peak = {}
    for name in ("video", "soft"):
        sm2 = color.AdaptiveSmoother() if name == "video" else color.SoftSmoother(0.8)
        tracker, vals, seen = color.JumpTracker(), [], None
        rng = np.random.default_rng(1)
        for k in range(60):
            g = int(100 + rng.integers(-14, 15))
            colors = tracker.update(plan.compute(flat(g), k, 100 + k * dt))
            arr, off = color.device_rows(colors, 0)
            jump = None if seen is None else colors.jump_counts[0] != seen
            seen = colors.jump_counts[0]
            r = sm2.update(arr, off, now=100 + k * dt, **({"jump": jump} if name == "video" else {}))
            vals.append(r[20, 2])
        peak[name] = np.std(vals[10:])
    check(peak["soft"] < peak["video"] * 0.6, f"flicker std {peak['video']:.2f} (video) -> {peak['soft']:.2f} (soft)")


class FakeDev:
    def __init__(self):
        self.sent = []

    async def on(self):
        pass

    off = refresh_session = on

    async def set_segment_effect(self, effect):
        await asyncio.sleep(0.06)
        self.sent.append((time.perf_counter(), effect.id, effect.states[20], None))

    async def set_lighting_effect(self, effect):
        await asyncio.sleep(0.06)
        self.sent.append((time.perf_counter(), effect.id, effect.sequence[20], effect.transition))


class FakeCapture:
    """Bright, then a soft change, then a frozen screen; a cut to dark at the end."""
    name = "gdi"
    fallback_reason = None
    retry_dxgi = False

    def __init__(self):
        self.n = 0

    def grab(self, timeout_ms=0):
        self.n += 1
        if self.n <= 20:
            return flat(130)
        if self.n <= 32:
            return flat(130 - 5 * (self.n - 20))
        if self.n >= 160:
            return flat(25)
        return None

    def close(self):
        pass


def run_sender(tuning, switch_to=None, seconds=6.0):
    dev = FakeDev()

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return dev

    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: FakeCapture()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, **tuning}
    try:
        ctl = engine.AmbilightController()
        ctl.set_smoothing(tuning["smoothing"])
        ctl.set_mode(tuning.get("mode", engine.MODE_VIDEO))
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all",
                    "mappings": [{"start": 0, "end": 49, "edge": "bottom"}]}])
        time.sleep(1.5)
        if switch_to:
            ctl.set_mode(switch_to)
        time.sleep(seconds - 1.5)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    return dev.sent


def check_common(sent):
    ids = {x[1] for x in sent}
    check(len(ids) == 1 and len(next(iter(ids))) == 32, "one stable 32-hex effect id")
    check(all(isinstance(n, int) for x in sent for n in x[2]), "device receives integers")


def test_sender():
    print("Sender, strip fades by itself (hw_transition):")
    sent = run_sender({"smoothing": "medium", "hw_transition": True})
    check_common(sent)
    check(all(len(x[2]) == 3 for x in sent), "lighting effect colors are (h, s, v)")
    v, tr = [x[2][2] for x in sent], [x[3] for x in sent]
    print("       v:", v, "transition:", tr)
    cut = next(i for i, val in enumerate(v) if val <= 8)
    check(tr[0] == 0 and tr[cut] == 0, "first frame and scene cut use transition 0")
    check(cut > 2 and all(t == settings.DEFAULT_TUNING["transition_ms"] for t in tr[1:cut]), "gradual changes use transition_ms")
    check(v[cut] == v[-1], "the cut lands in a single send")

    print("Sender, smoothing off:")
    sent = run_sender({"smoothing": "off", "hw_transition": True})
    check(bool(sent) and all(x[3] == 0 for x in sent), "never fades")

    print("Sender, soft mode:")
    # "Respuesta: Suave" sends every step (the other options send fades in coarser steps)
    sent = run_sender({"smoothing": "off", "hw_transition": False, "mode": engine.MODE_SOFT,
                       "response": "smooth"}, seconds=8.0)
    check_common(sent)
    v = [x[2][2] for x in sent]
    check(max(abs(np.diff(v))) <= 4 and v[-1] <= 8, f"even the cut is gradual: {v}")
    sent = run_sender({"smoothing": "low", "hw_transition": False}, switch_to=engine.MODE_SOFT)
    check(len(sent) > 5, "switching mode while running keeps sending")

    print("Sender, plain segment colors (hw_transition off):")
    sent = run_sender({"smoothing": "high", "hw_transition": False, "response": "smooth"})
    check_common(sent)
    check(all(x[3] is None and len(x[2]) == 4 for x in sent), "uses the segment command")
    v = [x[2][2] for x in sent]
    t = [x[0] for x in sent]
    cut = next(i for i, val in enumerate(v) if val <= 8)
    v, t = v[:cut], t[:cut]
    check(len(set(v)) >= 5 and max(abs(np.diff(v))) <= 6, f"fade is finished on a frozen screen: {v}")
    # A gap is fine only while waiting for the smallest step the device takes (1 unit)
    stalls = [b - a for a, b, va, vb in zip(t, t[1:], v, v[1:]) if abs(va - vb) > 1]
    check(bool(stalls) and max(stalls) < 0.25, f"no stalls mid-fade (max gap {max(stalls) * 1000:.0f} ms)")


if __name__ == "__main__":
    app = gui.QApplication.instance() or gui.QApplication([])
    test_color()
    test_smoothing()
    test_motion()
    test_trail()
    test_soft()
    test_sender()
    print("\nAll smoothing checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
