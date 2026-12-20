"""Checks for the Christmas mode and the center line (no hardware, no screen).

    python tools/test_xmas.py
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
import xmas  # noqa: E402

failures = []
MAPPED = np.r_[np.ones(43, bool), np.zeros(7, bool)]


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def frames(scene, seconds=30.0, step=0.27, mapped=MAPPED, t0=1000.0):
    lights = xmas.ChristmasLights(mapped)
    return [lights.render(scene, t0 + k * step) for k in range(int(seconds / step))]


def test_scenes():
    print("Christmas scenes:")
    bad = []
    for scene in xmas.SCENE_KEYS:
        fr = frames(scene)
        v = np.array([f[0] for f in fr])
        off = np.array([f[1] for f in fr])
        ok = (np.all(v[..., 0] >= 0) and np.all(v[..., 0] < 360) and np.all(v[..., 1] >= 1)
              and np.all(v[..., 1] <= 100) and np.all(v[..., 2] >= 0) and np.all(v[..., 2] <= 100)
              and off[:, 43:].all() and not np.isnan(v).any())
        lit = v[:, :43, 2].mean() > 8
        alive = np.abs(np.diff(v[:, :43], axis=0)).max() > 2
        if not (ok and lit and alive):
            bad.append(f"{scene}: valid={ok} lit={lit} moves={alive}")
    check(not bad, f"{len(xmas.SCENE_KEYS)} scenes: valid colors, unmapped rows off, lit and animated {bad or ''}")

    v = np.array([f[0][:43] for f in frames("arbol")])
    hues = {round(h / 30) * 30 % 360 for h in v[0, :, 0]}
    check({0, 30, 120, 210, 240, 300, 330} & hues and len(hues) >= 5,
          f"tree: bulbs of 5+ different colors along the string ({sorted(hues)})")
    check(v[:, :, 2].min() > 50, "tree: bulbs stay on, they shimmer instead of blinking off")

    v = np.array([f[0][:43, 2] for f in frames("hadas", 40)])
    corr = np.corrcoef(v.T)
    off_diag = np.abs(corr[~np.eye(43, dtype=bool)])
    check(np.nanmean(off_diag) < 0.25, f"fairy lights twinkle independently (mean correlation {np.nanmean(off_diag):.2f})")
    peaks = (v > 60).mean()
    check(0.03 < peaks < 0.5, f"fairy lights: a share of lights is bright at any time ({peaks:.0%})")

    h, s, _ = xmas.incandescent(np.array([32.0, 32.0]), np.array([58.0, 58.0]), np.array([90.0, 10.0]))
    check(h[1] < h[0] - 5 and s[1] > s[0] + 10, f"incandescent dimming turns warmer ({h[0]:.0f}->{h[1]:.0f} deg)")
    h, _, _ = xmas.incandescent(np.array([225.0]), np.array([100.0]), np.array([10.0]))
    check(abs(h[0] - 225) < 1, "...but a blue bulb stays blue")

    v = np.array([f[0][:43] for f in frames("baston", 20)])
    reds = (v[..., 1] > 80) & ((v[..., 0] < 15) | (v[..., 0] > 345))
    whites = v[..., 1] < 40
    check(reds.mean() > 0.25 and whites.mean() > 0.25, "candy cane: red and white stripes")
    first_red = [int(np.argmax(r)) for r in reds[:20]]
    check(len(set(first_red)) > 2, "...that glide along the strip")

    fr = frames("show", seconds=4 * xmas.SHOW_SCENE_S, step=0.27, t0=0.0)
    v = np.array([f[0][:43, 2] for f in fr])
    jumps = np.abs(np.diff(v, axis=0)).mean(axis=1)
    check(jumps.max() < 25, f"show: scenes change with crossfades (largest average step {jumps.max():.1f})")

    one = xmas.ChristmasLights(np.ones(1, bool)).render("hadas", 3.0)[0]
    check(one.shape == (1, 3), "bulbs (one row) work too")


def test_center_line():
    print("Center line:")
    h, w = 360, 640
    img = np.full((h, w, 3), 10, np.uint8)
    img[h // 2 - 15:h // 2 + 15, : w // 2] = (255, 0, 0)
    img[h // 2 - 15:h // 2 + 15, w // 2:] = (0, 0, 255)
    img[:h // 2, w // 2 - 20:w // 2 + 20] = (0, 255, 0)      # vertical band: green on top ...
    img[h // 2:, w // 2 - 20:w // 2 + 20] = (255, 0, 255)  # ... magenta below
    img[-20:, :] = (0, 255, 0)
    img[:20, :] = (255, 255, 0)
    strip = color.DevicePlan(0, 50, (("center", list(range(10)), False), ("bottom", list(range(10, 20)), False),
                                     ("center", list(range(20, 30)), True),
                                     ("vcenter", list(range(30, 40)), False)), "all")
    bulb = color.DevicePlan(1, 0, None, "all")
    out = color.SamplingPlan((h, w, 3), [strip, bulb]).compute(img)
    seg = out.seg_colors[0]
    check(seg[0][0] in (0, 359) and seg[9][0] == 240, f"center line reads the middle of the picture, left to right "
          f"(hue {seg[0][0]} -> {seg[9][0]})")
    check(seg[20][0] == 240 and seg[29][0] in (0, 359), "reverse works on the center line")
    check(all(abs(s[0] - 120) < 3 for s in seg[10:20]), "the bottom border is unaffected")
    check(out.bulb_colors[1] is not None, "bulbs still get their color")
    check(abs(seg[31][0] - 120) < 15 and abs(seg[38][0] - 300) < 15,
          f"vertical center line reads the middle column, top to bottom (hue {seg[31][0]} -> {seg[38][0]})")


def test_config_and_gui():
    print("Config and window:")
    import engine
    import gui
    import settings

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "cfg.json")
    maps = [{"start": 0, "end": 9, "edge": "bottom"}, {"start": 10, "end": 19, "edge": "center", "reverse": True},
            {"start": 20, "end": 29, "edge": "vcenter"}]
    with open(path, "w") as f:
        json.dump({"devices": [{"ip": "1.2.3.4", "type": "L930", "mappings": maps}],
                   "tuning": {"mode": "xmas", "xmas_scene": "nieve", "music_effect": "golpes"}}, f)
    settings.CONFIG_FILE = path
    devices, _ = settings.load_config()
    check(devices[0]["mappings"] == maps, "center mappings load from the config")
    app = gui.QApplication.instance() or gui.QApplication([])
    ctl = engine.AmbilightController()
    win = gui.MainWindow(ctl, None)
    items = [win.effect_box.itemText(i) for i in range(win.effect_box.count())]
    check(ctl.mode == "xmas" and len(items) == len(xmas.SCENES) and win.effect_box.currentIndex() == xmas.SCENE_KEYS.index("nieve")
          and not win.palette_box.isEnabled() and not win.smoothing_box.isEnabled(),
          "Christmas mode lists the scenes in Efecto, palette and smoothing disabled")
    win._on_effect_activated(xmas.SCENE_KEYS.index("chimenea"))
    win.mode_box.setCurrentIndex(gui.MODE_KEYS.index("music"))
    win._on_mode_activated(gui.MODE_KEYS.index("music"))
    check(win.effect_box.count() == len(gui.EFFECTS) and gui.EFFECT_KEYS[win.effect_box.currentIndex()] == "golpes",
          "back in music mode the music effects return, with the saved one selected")
    with open(path) as f:
        tuning = json.load(f)["tuning"]
    check(tuning["xmas_scene"] == "chimenea" and tuning["mode"] == "music", "scene and mode are saved")
    win.close()
    app.processEvents()


def test_sender():
    print("Sender in Christmas mode (fake strip, frozen screen):")
    import engine
    import gui
    import settings

    sent = []

    class Dev:
        async def on(self):
            pass

        off = refresh_session = on

        async def set_segment_effect(self, effect):
            await asyncio.sleep(0.25)
            sent.append([st for st in effect.states])

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return Dev()

    class Cap:
        name, fallback_reason, retry_dxgi = "gdi", None, False

        def __init__(self):
            self.n = 0

        def grab(self, timeout_ms=0):
            self.n += 1
            return np.full((360, 640, 3), 90, np.uint8) if self.n < 3 else None

        def close(self):
            pass

    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, "mode": engine.MODE_XMAS, "xmas_scene": "hadas"}
    try:
        app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
        ctl = engine.AmbilightController()
        ctl.set_mode(engine.MODE_XMAS)
        ctl.set_xmas_scene("hadas")
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all",
                    "mappings": [{"start": 0, "end": 42, "edge": "bottom"}]}])
        time.sleep(4.0)
        ctl.set_xmas_scene("arbol")
        time.sleep(1.5)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    v = np.array([[st[2] for st in s] for s in sent])
    check(len(sent) / 5.5 > 3.0, f"keeps sending with a frozen screen ({len(sent) / 5.5:.1f} per second)")
    check(np.abs(np.diff(v[: int(len(v) * 4 / 5.5), :43], axis=0)).max() > 5, "the fairy lights twinkle")
    hues = {st[0] // 30 for st in sent[-1][:43]}
    check(len(hues) >= 4, f"switching to the tree while running shows the colored bulbs ({len(hues)} hue groups)")
    check(all(s[45][2] == 1 for s in sent), "unmapped segments stay off")


if __name__ == "__main__":
    test_scenes()
    test_center_line()
    test_config_and_gui()
    test_sender()
    print("\nAll Christmas checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
