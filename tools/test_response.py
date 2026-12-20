"""Checks for "Respuesta" (Rápida / Equilibrada / Suave): scene cuts must not wait behind
small, gradual updates that keep the strip busy.

    python tools/test_response.py

No hardware: a fake capture plays a synthetic video (slow changes, a scene cut every ~3 s)
and a fake L930 records every write, taking 395 ms like the real one.
"""

import asyncio
import itertools
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

failures = []

W, H = 640, 360
SEND_S = 0.395
SECONDS = 30.0
MAPPING = [{"start": 0, "end": 49, "edge": "bottom"}]


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def hsv_rgb(h, s, v):
    """Vectorized: h degrees, s/v 0-1 (arrays) -> float RGB 0-255, shape (..., 3)."""
    h = np.asarray(h, dtype=np.float64) % 360.0
    c = v * s
    x = c * (1 - np.abs((h / 60.0) % 2 - 1))
    m = v - c
    z = np.zeros_like(h)
    k = (h // 60).astype(int) % 6
    r = np.choose(k, [c, x, z, z, x, c])
    g = np.choose(k, [x, c, c, x, z, z])
    b = np.choose(k, [z, z, x, c, c, x])
    return np.stack([r + m, g + m, b + m], axis=-1) * 255.0


class Video:
    """Slow scenes (every column drifts by ~1.5 % brightness and ~1.5 deg per second) with
    a cut to a scene of different colors every 2.6-3.4 s. Records when the capture first
    returned each cut."""

    def __init__(self, seed, seconds):
        rng = np.random.default_rng(seed)
        self.cuts = []
        t = 1.5
        while t < seconds - 1.0:
            self.cuts.append(t)
            t += rng.uniform(2.6, 3.4)
        # Every cut moves the colors by at least 90 deg
        self.base = np.cumsum(rng.uniform(90, 270, len(self.cuts) + 1)) % 360.0
        self.phase = rng.uniform(0, 2 * np.pi, (len(self.cuts) + 1, 16))
        self.cut_seen = [None] * len(self.cuts)
        self.t0 = None

    def scene_at(self, t):
        return int(np.searchsorted(self.cuts, t, side="right"))

    def hue(self, t):
        return (self.base[self.scene_at(t)] + 1.5 * t) % 360.0

    def frame(self, t):
        k = self.scene_at(t)
        cols = np.arange(16)
        v = 0.55 + 0.05 * np.sin(2 * np.pi * t / 20.0 + self.phase[k])
        rgb = hsv_rgb(self.hue(t) + cols * 3.0, np.full(16, 0.8), v)
        row = np.repeat(rgb, W // 16, axis=0).astype(np.uint8)
        return np.broadcast_to(row, (H, W, 3))

    def grab(self):
        now = time.perf_counter()
        if self.t0 is None:
            self.t0 = now
        t = now - self.t0
        k = self.scene_at(t)
        if k > 0 and self.cut_seen[k - 1] is None:
            self.cut_seen[k - 1] = now
        return self.frame(t)


class Dev:
    def __init__(self, sent):
        self.sent = sent

    async def on(self):
        pass

    off = refresh_session = on

    async def set_segment_effect(self, effect):
        self.sent.append((time.perf_counter(), [tuple(st[:3]) for st in effect.states]))
        await asyncio.sleep(SEND_S)


def run(source, seconds, **tuning):
    """Run the app on a fake strip; ``source.grab()`` gives the pictures."""
    import engine
    import gui
    import settings

    sent = []

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return Dev(sent)

    class Cap:
        name, fallback_reason, retry_dxgi = "gdi", None, False

        def grab(self, timeout_ms=0):
            return source.grab()

        def close(self):
            pass

    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, **tuning}
    try:
        app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
        ctl = engine.AmbilightController()
        ctl.set_letterbox({"mode": settings.letterbox.MODE_OFF})
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all", "mappings": MAPPING}])
        time.sleep(seconds)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    return sent


def hue_close(a, b, tol=30):
    d = abs(a - b) % 360
    return min(d, 360 - d) <= tol


def analyse(video, sent):
    """(busy share in the slow stretches, cut->request delays (ms), number of sends)."""
    t0 = video.t0
    # Slow stretches: from 1 s after a cut (or the start) to the next cut
    marks = [0.0] + list(video.cuts) + [SECONDS]
    slow = [(t0 + a + 1.0, t0 + b) for a, b in itertools.pairwise(marks) if b - a > 1.0]
    busy = total = 0.0
    for a, b in slow:
        total += b - a
        for ts_, _ in sent:
            busy += max(0.0, min(b, ts_ + SEND_S) - max(a, ts_))
    delays = []
    for k, seen_at in enumerate(video.cut_seen):
        if seen_at is None:
            continue
        hue = video.hue(video.cuts[k] + 0.01)
        for ts_, states in sent:
            if ts_ >= seen_at and sum(hue_close(h, hue + 20) for h, _, _ in states[:50]) >= 35:
                delays.append((ts_ - seen_at) * 1000.0)
                break
    return busy / max(total, 1e-9), np.array(delays), len(sent)


def test_decision():
    print("Send policy:")
    import engine

    rng = np.random.default_rng(1)
    same = True
    for _ in range(400):
        a = rng.uniform([0, 1, 1], [360, 100, 100], (50, 3)).round().astype(np.float32)
        b = a.copy()
        rows = rng.integers(0, 50, 5)
        b[rows] = np.clip(b[rows] + rng.normal(0, 4, (5, 3)), 1, 100).round()
        off_a, off_b = rng.random(50) < 0.1, rng.random(50) < 0.1
        if rng.random() < 0.7:
            off_b = off_a
        eps = (rng.choice([1.0, 4.0]), rng.choice([1.0, 3.0]))
        same = same and engine.send_decision(None, (a, off_a), (b, off_b), eps)[0] == \
            engine.payload_changed((a, off_a), (b, off_b), *eps)
    check(same, "Suave: exactly the filter used until 5.6 (400 random payloads)")
    prof = engine.RESPONSE_PROFILES["balanced"]
    base = np.tile([[200.0, 80.0, 50.0]], (50, 1)).astype(np.float32)
    off = np.zeros(50, bool)

    def step(dv=0.0, dh=0.0, row=7):
        b = base.copy()
        b[row, 2] += dv
        b[row, 0] = (b[row, 0] + dh) % 360
        return b, off

    eps = (4.0, 3.0)
    check(engine.send_decision(prof, (base, off), step(dv=3), eps) == (False, False), "a 3-point step waits")
    check(engine.send_decision(prof, (base, off), step(dv=3), eps, since_last_s=2.5)[0], "... until max_s")
    check(engine.send_decision(prof, (base, off), step(dv=7), eps) == (True, False), "7 points: gradual send")
    check(engine.send_decision(prof, (base, off), step(dv=20), eps) == (True, True), "20 points in one zone: urgent")
    check(engine.send_decision(prof, (base, off), step(dh=40), eps) == (True, True), "40 deg on a saturated zone: urgent")
    check(engine.send_decision(prof, (base, off), step(dv=2), eps, urgent=True) == (False, True),
          "a cut with nothing new to show sends nothing")
    st = engine.LoopStats(interval=0.0)
    st.add_send("1.2.3.4", 395.0)
    st.add_urgent_wait(12.0)
    time.sleep(0.01)
    line = st.maybe_report() or ""
    check("busy=" in line and "urgent_wait=12ms" in line, f"[stats] shows busy and urgent wait: {line[-60:]}")


def test_sender():
    print(f"Sender (fake strip, {SEND_S * 1000:.0f} ms per write, slow video with a cut every ~3 s):")
    results = {}
    for response in ("smooth", "balanced", "fast"):
        video = Video(4, SECONDS)
        sent = run(video, SECONDS, response=response)
        busy, delays, n = analyse(video, sent)
        results[response] = (busy, delays, n)
        print(f"       {response:9s}: busy {busy * 100:3.0f} % in slow stretches, cut -> request "
              f"mean {delays.mean():.0f} ms / max {delays.max():.0f} ms ({len(delays)} cuts), {n} sends")
    busy, delays, n_smooth = results["smooth"]
    check(busy >= 0.75 and delays.mean() >= 100,
          "Suave: as before, the strip is busy nearly all the time and cuts wait")
    for response in ("balanced", "fast"):
        busy, delays, n = results[response]
        check(busy <= 0.5, f"{response}: busy {busy * 100:.0f} % in slow stretches (<= 50 %)")
        check(len(delays) >= len(results["smooth"][1]) - 1 and delays.mean() <= 60,
              f"{response}: cut -> request {delays.mean():.0f} ms on average (<= 60 ms)")
        check(n <= n_smooth, f"{response}: {n} sends, no more than Suave ({n_smooth})")


class Fade:
    """A slow fade (3 s) from bright orange to dim blue, then a still picture."""

    t0 = None

    def grab(self):
        now = time.perf_counter()
        if self.t0 is None:
            self.t0 = now
        x = min(1.0, max(0.0, (now - self.t0 - 0.5) / 3.0))
        rgb = hsv_rgb(30 + 190 * x, 0.9, 0.85 - 0.6 * x).astype(np.uint8)
        return np.broadcast_to(rgb, (H, W, 3))


def test_fades():
    print("Fades:")
    finals = {}
    for response in ("smooth", "balanced", "fast"):
        # Rápida sends what is left of a fade up to 4 s after its last step
        sent = run(Fade(), 9.0, response=response)
        finals[response] = np.array(sent[-1][1][:50], dtype=float)
        n_mid = sum(1 for ts_, _ in sent)
        print(f"       {response:9s}: {n_mid} sends, final {finals[response][0]}")
    for response in ("balanced", "fast"):
        diff = np.abs(finals[response] - finals["smooth"]).max()
        check(diff <= 1, f"{response}: the fade ends on its final value (max difference {diff:.0f})")


def test_window():
    print("Window:")
    import engine
    import gui
    import settings

    path = os.path.join(tempfile.mkdtemp(), "cfg.json")
    with open(path, "w") as f:
        json.dump({"devices": [{"ip": "1.2.3.4", "type": "L930", "mappings": MAPPING}],
                   "tuning": {"mode": "video", "response": "nonsense"}}, f)
    settings.CONFIG_FILE = path
    check(engine.load_tuning()["response"] == "balanced", "default and invalid values: Equilibrada")
    app = gui.QApplication.instance() or gui.QApplication([])
    ctl = engine.AmbilightController()
    win = gui.MainWindow(ctl, None)
    check(win.response_box.currentText() == "Equilibrada"
          and [win.response_box.itemText(i) for i in range(3)] == ["Rápida", "Equilibrada", "Suave"],
          "the selector shows Rápida / Equilibrada / Suave")
    win._on_response_activated(0)
    app.processEvents()
    with open(path) as f:
        saved = json.load(f)["tuning"]
    check(ctl.response == "fast" and saved.get("response") == "fast", "choosing one acts at once and is saved")
    win._on_mode_activated(gui.MODE_KEYS.index("music"))
    check(not win.response_box.isEnabled(), "disabled in the music mode")
    win._on_mode_activated(gui.MODE_KEYS.index("soft"))
    check(win.response_box.isEnabled(), "enabled in the soft mode")
    win.close()


if __name__ == "__main__":
    test_decision()
    test_sender()
    test_fades()
    test_window()
    print("\nAll response checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
