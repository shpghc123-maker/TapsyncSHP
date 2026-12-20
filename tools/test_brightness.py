"""Checks for the dark-video controls: "Brillo mínimo" and "Realce de oscuros".

    python tools/test_brightness.py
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


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def test_curves():
    print("Curves:")
    v = np.linspace(0, 100, 1001)
    check(np.allclose(color.lift_floor(v, 0), v) and np.allclose(color.boost_dark(v, 0), v),
          "0 = exactly the current behaviour")
    for floor in (10, 30, 60):
        out = color.lift_floor(v, floor)
        check(out[0] == 0 and out[-1] == 100 and np.all(np.diff(out) >= -1e-9)
              and out[v >= color.FLOOR_RAMP].min() >= floor
              and np.abs(np.diff(out[v >= color.FLOOR_RAMP])).max() < 0.2,
              f"minimum {floor} %: black stays black, lit >= {floor} %, 100 stays 100, smooth above the ramp")
    for amount in (25, 100):
        out = color.boost_dark(v, amount)
        check(out[0] == 0 and out[-1] == 100 and np.all(np.diff(out) >= 0) and np.all(out >= v - 1e-9),
              f"dark boost {amount}: only raises, keeps 0 and 100")
    dark, bright = color.boost_dark(np.array([5.0, 90.0]), 100)
    check(dark > 30 and bright - 90 < 7, f"dark boost lifts dark ({5}->{dark:.0f}) much more than bright (90->{bright:.0f})")


class Dev:
    def __init__(self, sent):
        self.sent = sent

    async def on(self):
        pass

    off = refresh_session = on

    async def set_segment_effect(self, effect):
        await asyncio.sleep(0.1)
        self.sent.append([st[2] for st in effect.states])


def run(level, minimum=0.0, boost=0.0, mode="video", change_to=None):
    """Send a static screen of brightness ``level`` (0-255, bottom half) to a fake strip."""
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
            img = np.zeros((360, 640, 3), np.uint8)
            img[:, :320] = (level, int(level * 0.8), int(level * 0.6))
            return img

        def close(self):
            pass

    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, "mode": mode, "min_brightness": minimum, "dark_boost": boost}
    try:
        app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
        ctl = engine.AmbilightController()
        # The black half must stay on the strip (auto black bars would crop it away)
        ctl.set_letterbox({"mode": settings.letterbox.MODE_OFF})
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all",
                    "mappings": [{"start": 0, "end": 39, "edge": "bottom"}]}])
        time.sleep(2.5)
        if change_to is not None:
            ctl.set_brightness_controls(*change_to)
            time.sleep(1.5)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    last = np.array(sent[-1][:40])
    return last[:18].mean(), last[23:].max()     # lit half, black half


def test_sender():
    print("Sender (fake strip, dark video: left half dim, right half black):")
    base_lit, _ = run(30)
    floor_lit, floor_black = run(30, minimum=30)
    boost_lit, _ = run(30, boost=80)
    check(base_lit < 15, f"a dark video gives a dim strip as before ({base_lit:.0f} %)")
    check(floor_lit >= 30 and floor_black <= 1, f"minimum 30 %: lit zones {floor_lit:.0f} %, black zones stay off")
    check(boost_lit > base_lit * 1.8, f"dark boost brightens the dark scene ({base_lit:.0f} -> {boost_lit:.0f} %)")
    live_lit, _ = run(30, change_to=(40, 0))
    check(live_lit >= 40, f"moving the slider while running applies at once ({live_lit:.0f} %)")
    bright_lit, _ = run(230, minimum=30)
    plain_bright, _ = run(230)
    check(abs(bright_lit - plain_bright) < 0.35 * (100 - plain_bright) + 3,
          f"bright scenes barely change ({plain_bright:.0f} -> {bright_lit:.0f} %)")


def test_window():
    print("Window:")
    import engine
    import gui
    import settings

    path = os.path.join(tempfile.mkdtemp(), "cfg.json")
    with open(path, "w") as f:
        json.dump({"devices": [{"ip": "1.2.3.4", "type": "L930", "mappings": []}],
                   "tuning": {"mode": "video", "min_brightness": 20}}, f)
    settings.CONFIG_FILE = path
    app = gui.QApplication.instance() or gui.QApplication([])
    ctl = engine.AmbilightController()
    win = gui.MainWindow(ctl, None)
    check(win.min_slider.value() == 20 and win.boost_slider.value() == 0 and win.min_value.text() == "20 %",
          "sliders show the saved values")
    win.min_slider.setValue(35)
    win.boost_slider.setValue(60)
    check(ctl.min_brightness == 35 and ctl.dark_boost == 60, "moving them updates the running settings at once")
    deadline = time.time() + 2
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.05)
    with open(path) as f:
        tuning = json.load(f)["tuning"]
    check(tuning.get("min_brightness") == 35 and tuning.get("dark_boost") == 60, "and they are saved")
    win._on_mode_activated(gui.MODE_KEYS.index("music"))
    check(not win.min_slider.isEnabled() and not win.boost_slider.isEnabled(), "disabled in the music mode")
    win._on_mode_activated(gui.MODE_KEYS.index("soft"))
    check(win.min_slider.isEnabled(), "enabled again in the soft mode")
    ctl2 = engine.AmbilightController()
    check(ctl2.min_brightness == 35 and ctl2.dark_boost == 60, "reloaded on the next start")
    win.close()


if __name__ == "__main__":
    test_curves()
    test_sender()
    test_window()
    print("\nAll brightness checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
