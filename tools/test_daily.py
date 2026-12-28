"""
Everyday-use checks (fake lights, real processes, no hardware, no network).

    python tools/test_daily.py                    # everything
    python tools/test_daily.py instance startup   # only some groups

Covers: only one copy of the app runs, "--startup" (start with Windows) syncs from the
tray without a window and waits for lights that are not there yet, the Stop button, the
maximum brightness, what happens to the lights on Stop, natural whites on bulbs, the
signal / overheating line, and that the window is entirely in Spanish.
"""

import ast
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import numpy as np  # noqa: E402
import test_controller as fakes  # noqa: E402
import test_reliability as rel  # noqa: E402
from tapo.requests import LightingEffect, LightingEffectPreset, LightingEffectType  # noqa: E402

import color  # noqa: E402
import engine  # noqa: E402
import gui  # noqa: E402
import lights  # noqa: E402
import settings  # noqa: E402
import zones  # noqa: E402

NET, STRIP, BULB = fakes.NET, fakes.STRIP, fakes.BULB
check, failures = rel.check, rel.failures


# -----------------------------
# The app in another process, with its own settings folder and fake lights
# -----------------------------

APP = """
import os, sys, threading, time
sys.path[:0] = [{root!r}, {tools!r}]
import settings
settings.CONFIG_FILE = {config!r}
settings._runtime_path = lambda name: os.path.join({folder!r}, name)
os.environ["TAPO_USERNAME"], os.environ["TAPO_PASSWORD"] = {email!r}, {password!r}
import test_controller as fakes, test_reliability as rel
import engine, gui, instance
instance.APP_ID = {name!r}
engine.ApiClient, engine.discover_devices = rel.Client, fakes.fake_discover
settings.capture.create_capture = lambda *_: rel.Screen()
if {offline!r}:
    fakes.NET.offline.update({{fakes.STRIP, fakes.BULB}})
commands = []
threading.Thread(target=lambda: [commands.append(ln.strip()) for ln in sys.stdin], daemon=True).start()
class Window(gui.MainWindow):
    # Reports what a person would see, and obeys the lines written to stdin
    def __init__(self, *args):
        super().__init__(*args)
        self.seen = None
        self.watch = gui.QTimer(self)
        self.watch.timeout.connect(self.look)
        self.watch.start(50)
    def look(self):
        now = (self.isVisible(), self._running, sum(fakes.NET.sends.values()) > 0, rel.Screen.grabs > 0,
               any(isinstance(w, gui.QMessageBox) for w in gui.QApplication.topLevelWidgets()))
        if now != self.seen:
            self.seen = now
            print("state visible=%d running=%d sending=%d capturing=%d box=%d" % now, flush=True)
        while commands:
            command = commands.pop(0)
            if command == "online":
                fakes.NET.offline.clear()
            elif command == "hide":
                self.close()
            elif command == "start":
                self.save_and_start()
            elif command == "quit":
                fakes.NET.hang_off.add(fakes.STRIP)
                self.quit_app()
gui.MainWindow = Window
gui.main()
"""


class App:
    """One copy of the app running in its own process."""

    def __init__(self, name, *args, devices=None, password="test", offline=False):
        folder = tempfile.mkdtemp(prefix="tapsyncshp-test-")
        config = os.path.join(folder, "tapo_devices.json")
        with open(config, "w") as f:
            json.dump({"devices": fakes.CONFIG if devices is None else devices, "letterbox": {"mode": "off"}}, f)
        code = APP.format(root=ROOT, tools=os.path.join(ROOT, "tools"), config=config, folder=folder, name=name,
                          email="test@example.com", password=password, offline=offline)
        self.lines = []
        self.proc = subprocess.Popen([sys.executable, "-c", code, *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     encoding="utf-8", errors="replace")
        threading.Thread(target=lambda: self.lines.extend(iter(self.proc.stdout.readline, "")), daemon=True).start()

    def state(self):
        last = [ln for ln in list(self.lines) if ln.startswith("state ")]
        return dict(p.split("=") for p in last[-1].split()[1:]) if last else {}

    def wait(self, timeout=10.0, **want):
        return fakes.wait_until(lambda: all(self.state().get(k) == str(v) for k, v in want.items())
                                and bool(self.state()), timeout)

    def tell(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def exited(self, timeout=10.0):
        try:
            return self.proc.wait(timeout) == 0
        except subprocess.TimeoutExpired:
            return False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()


def unique():
    return "tapsyncshp-test-" + uuid.uuid4().hex[:8]


# -----------------------------
# Checks
# -----------------------------

def test_instance():
    print("opening the app twice:")
    name = unique()
    with App(name) as first:
        check(first.wait(visible=1), f"the first copy opens its window ({first.state()})")
        first.tell("hide")
        check(first.wait(visible=0), "(hidden in the tray)")
        with App(name) as second:
            check(second.exited(), "the second copy closes by itself")
            check(not second.state(), "without ever showing a window")
        check(first.wait(visible=1), "and the first one comes back to the front")
        first.tell("hide")
        first.wait(visible=0)
        with App(name, "--startup") as third:
            check(third.exited(), "started by Windows while already open: it closes too")
        time.sleep(0.5)
        check(first.state().get("visible") == "0", "and does not bring the window up")

        # Quit takes a moment (the lights are being switched off): a new copy waits for it
        first.tell("start")
        first.wait(sending=1)
        first.tell("quit")
        time.sleep(0.3)
        with App(name) as fourth:
            overlap = fakes.wait_until(lambda: fourth.state() and first.proc.poll() is None, 1.5)
            check(first.exited(), "the first copy ends")
            check(fourth.wait(visible=1) and not overlap,
                  "opened while the other was still switching the lights off: it waits and then opens")
            fourth.proc.kill()
            fourth.proc.wait()
        with App(name) as fifth:
            check(fifth.wait(visible=1), "after a crash the app can be opened again")


def test_startup():
    print("start with Windows (--startup):")
    with App(unique(), "--startup") as app:
        check(app.wait(running=1, sending=1), f"it syncs by itself ({app.state()})")
        check(app.state().get("visible") == "0", "with no window")
    with App(unique(), "--startup", offline=True) as app:
        app.wait(running=1)
        time.sleep(4.0)
        s = app.state()
        check(s.get("running") == "1" and s.get("box") == "0", f"lights not there yet: it waits, no error ({s})")
        check(s.get("capturing") == "0", "without capturing the screen meanwhile")
        app.tell("online")
        check(app.wait(sending=1), "and they join when they answer")
    with App(unique(), "--startup", devices=[]) as app:
        check(app.wait(visible=1), "nothing configured: it opens the window instead")
    with App(unique(), "--startup", password="") as app:
        check(app.wait(visible=1) and app.state().get("box") == "0", "no credentials: the same")

    with rel.syncing(offline={STRIP, BULB}, lost_s=1.0, patient=True) as run:
        time.sleep(3.0)
        check(run.ctl.is_busy() and not [m for m in run.events.messages if m[2]],
              "it keeps waiting past the usual limit, with no error")
        t0 = time.monotonic()
        run.ctl.stop(join=True)
        check(fakes.wait_idle(run.ctl, 3) and time.monotonic() - t0 < 3, "Stop works while waiting")
    rel.Client.rejected = True
    try:
        with rel.syncing(patient=True) as run:
            check(fakes.wait_until(lambda: [m for m in run.events.messages if m[2]], 3),
                  "a wrong password is still reported at once")
    finally:
        rel.Client.rejected = False


class Lamp(rel.Light):
    """A light with a real state, which it reports and which every request changes."""
    all = {}        # noqa: RUF012 - ip -> state, set by the checks
    reads = 0
    mute = False    # does not answer get_device_info

    @property
    def now(self):
        return Lamp.all.setdefault(self.ip, {"device_on": False})

    async def get_device_info(self):
        await self._request()
        Lamp.reads += 1
        if Lamp.mute:
            raise fakes.FakeTapoError("no info")
        base = {"device_on": True, "brightness": 50, "hue": None, "saturation": None, "color_temp": 0,
                "lighting_effect": None, "default_states": None, "rssi": -52, "overheated": False}
        return types.SimpleNamespace(**{**base, **self.now})

    async def on(self):
        await super().on()
        self.now["device_on"] = True

    async def off(self):
        await super().off()
        self.now["device_on"] = False

    async def set_segment_effect(self, effect):
        await super().set_segment_effect(effect) if hasattr(effect, "states") else await self._send()
        self.now.update(device_on=True, lighting_effect=effect, sent=effect)

    async def set_lighting_effect(self, effect):
        await self._send()
        self.now.update(device_on=True, lighting_effect=effect, sent=effect)

    def set(self):
        dev, want = self, {"device_on": True}

        class Builder:
            def hue_saturation(self, h, s):
                want.update(hue=h, saturation=s, color_temp=0)
                return self

            def color_temperature(self, k):
                want.update(color_temp=k)
                return self

            def brightness(self, b):
                want["brightness"] = b
                return self

            def off(self):
                want["device_on"] = False
                return self

            async def send(self, _dev):
                await dev._send()
                dev.now.update(want, lighting_effect=None)
                Lamp.log.append((dev.ip, dict(want)))

        return Builder()

    log = []        # noqa: RUF012 - (ip, request) of every set()


class LampClient(rel.Client):
    async def _connect(self, ip):
        await super()._connect(ip)
        return Lamp(ip)


@contextlib.contextmanager
def lamps(states=None, color=(0, 0, 255), settings_=None, **kw):
    """syncing() with lights that have a state (``states``: ip -> what they show before)."""
    Lamp.all = {STRIP: {}, BULB: {}, **{ip: dict(s) for ip, s in (states or {}).items()}}
    Lamp.log, Lamp.reads = [], 0
    saved, rel.Client = rel.Client, LampClient
    shown, rel.Screen.color = rel.Screen.color, color
    tuning = engine.load_tuning
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, **(settings_ or {})}
    try:
        with rel.syncing(**kw) as run:
            yield run
    finally:
        rel.Client, rel.Screen.color, engine.load_tuning = saved, shown, tuning


def strip_level():
    """Brightness of the strip in its last write."""
    return max(v for _, _, v in rel.Light.sent[-1])


def test_ceiling():
    print("maximum brightness:")
    v = np.array([0.0, 1.0, 5.0, 20.0, 50.0, 100.0])
    check(np.array_equal(color.lift_floor(v, 0), v) and np.allclose(color.lift_floor(v, 20), color.lift_floor(v, 20, 100)),
          "100 % changes nothing")
    check(np.allclose(color.lift_floor(v, 0, 40), v * 0.4), "40 %: everything goes down in proportion")
    both = color.lift_floor(v, 20, 50)
    check(both[0] == 0 and both[-1] == 50 and 20 <= both[2] < 25 and np.all(np.diff(both) > 0),
          f"with a minimum, lit zones stay between both ({np.round(both, 1)})")
    check(color.lift_floor(v, 60, 30).max() == 30, "if the minimum is higher, the maximum wins")

    for mode in ("video", "soft", "xmas"):
        with lamps(color=(255, 255, 255), settings_={"max_brightness": 30.0, "mode": mode}) as run:
            run.wait_sends(4, STRIP)
            top = max(v for states in rel.Light.sent for _, _, v in states)
            check(top <= 30, f"mode {mode}: never above 30 % ({top} %)")
    with lamps(color=(255, 255, 255)) as run:
        run.wait_sends(2, STRIP)
        before = strip_level()
        run.ctl.set_brightness_controls(0, 0, 25)
        ok = fakes.wait_until(lambda: strip_level() == 25 and Lamp.log and Lamp.log[-1][1]["brightness"] == 25, 2)
        check(before == 100 and ok, f"moving the slider acts at once, strip and bulb ({before} -> {strip_level()} %)")

    # Small steps are not lost at night: what to send is decided before dimming
    counts = []
    for ceiling in (100.0, 20.0):
        with lamps(color=(100, 100, 100), settings_={"max_brightness": ceiling, "smoothing": "off"}) as run:
            run.wait_sends(2, STRIP)
            n0 = len(rel.Light.sent)
            for level in range(100, 190, 15):
                rel.Screen.color = (level,) * 3
                time.sleep(0.25)
            counts.append(len(rel.Light.sent) - n0)
    check(counts[1] >= counts[0] - 1 and counts[0] >= 4, f"dimmed, a fade gets as many steps ({counts})")


def test_stop():
    print("what Stop leaves:")
    warm = {"device_on": True, "color_temp": 2700, "brightness": 35, "hue": 0, "saturation": 0}
    red = {"device_on": True, "color_temp": 0, "brightness": 80, "hue": 5, "saturation": 90}

    def after(states, choice="restore", **kw):
        with lamps(states, settings_={"on_stop": choice}, **kw) as run:
            run.wait_sends(2, STRIP, BULB)
            run.ctl.stop(join=True)
            fakes.wait_idle(run.ctl)
            return Lamp.all[STRIP], Lamp.all[BULB]

    def same(now, want):
        return all(now.get(k) == v for k, v in want.items() if k not in ("hue", "saturation") or not want["color_temp"])

    strip, bulb = after({STRIP: red, BULB: warm}, "off")
    check(not strip["device_on"] and not bulb["device_on"], "«Apagar las luces» (default): both off")
    strip, bulb = after({STRIP: red, BULB: warm})
    check(same(strip, red) and strip["lighting_effect"] is None, f"a color comes back ({strip['hue']}, {strip['saturation']})")
    check(same(bulb, warm), f"a white comes back ({bulb['color_temp']} K, {bulb['brightness']} %)")
    strip, bulb = after({STRIP: {**red, "device_on": False}, BULB: {**warm, "device_on": False}})
    check(not strip["device_on"] and not bulb["device_on"], "lights that were off end up off")
    check(bulb["color_temp"] == 2700 and strip["hue"] == 5, "keeping their color for the next time")

    def effect(name, eid="x", custom=False, sequence=None):
        e = LightingEffect(name, LightingEffectType.Sequence, custom, True, 60, [(200, 80, 100)]).with_id(eid)
        return e.with_sequence(sequence) if sequence else e

    aurora = {"device_on": True, "lighting_effect": effect("Aurora")}
    check(after({STRIP: aurora})[0]["sent"] == LightingEffectPreset.Aurora, "a Tapo effect runs again")
    full = effect("Mine", "abc", True, [(10, 100, 100), (90, 100, 100)])
    mine = {"device_on": True, "lighting_effect": effect("Mine", "abc", True),
            "default_states": types.SimpleNamespace(state=types.SimpleNamespace(lighting_effect=full))}
    sent = after({STRIP: mine})[0]["sent"]
    check(getattr(sent, "id", None) == "abc" and len(sent.sequence) == 2, "one made in the app too, if the light describes it")
    strip = after({STRIP: {"device_on": True, "lighting_effect": effect("Other", "zzz", True)}})[0]
    check(strip["hue"] == 200 and strip["brightness"] == 60, "otherwise, its main color")
    ours = {"device_on": True, "lighting_effect": effect("TapsyncSHP", lights.EFFECT_ID_PREFIX + "0" * 12, True)}
    check(not after({STRIP: ours})[0]["device_on"], "left over from a sync that crashed: off")
    Lamp.mute = True
    try:
        strip, bulb = after({STRIP: red, BULB: warm})
        check(not strip["device_on"] and not bulb["device_on"], "a light that does not tell its state: off")
    finally:
        Lamp.mute = False

    with lamps({STRIP: red, BULB: warm}, settings_={"on_stop": "restore"}) as run:
        run.wait_sends(2, STRIP, BULB)
        NET.offline.add(BULB)
        time.sleep(1.2)
        NET.offline.clear()
        run.wait_sends(2, BULB)
        run.ctl.start(run.config, 0)
        run.wait_sends(2, STRIP, BULB)
        run.ctl.stop(join=True)
        fakes.wait_idle(run.ctl)
        check(same(Lamp.all[BULB], warm) and same(Lamp.all[STRIP], red),
              "also after an outage and after pressing Start again")


def test_whites():
    print("natural whites:")
    check(lights.white_kelvin(0, 0) == 6500 and lights.white_kelvin(220, 10) == 6500, "neutral and cold grays: 6500 K")
    warm = [lights.white_kelvin(30, s) for s in range(0, 19, 3)]
    check(warm == sorted(warm, reverse=True) and warm[-1] < 5500, f"warmer tints, lower temperature ({warm})")
    check(all(2500 <= lights.white_kelvin(h, s) <= 6500 for h in range(0, 361, 10) for s in range(19)),
          "always what the bulb accepts")
    switch = lights.WhiteSwitch()
    flips = [switch.update(s) for s in (30, 14, 11, 14, 16, 13, 17, 19, 16, 13)]
    check(flips == [False, False, True, True, True, True, True, False, False, False],
          "a gray at the limit does not flip back and forth")

    def requests(screen, **kw):
        with lamps(color=screen, **kw) as run:
            run.wait_sends(3, BULB)
            return [r for ip, r in Lamp.log if ip == BULB]

    got = requests((200, 200, 200))
    check(got and all(r["color_temp"] == 6500 and "hue" not in r for r in got), f"a gray screen: white light ({got[-1]})")
    got = requests((200, 40, 40))
    check(got and all(r["color_temp"] == 0 for r in got), "a red one: color")
    got = requests((200, 200, 200), settings_={"natural_whites": False})
    check(got and all("hue" in r for r in got), "unchecked: as before")
    config = [fakes.CONFIG[0], {**fakes.CONFIG[1], "type": "Generic"}]
    got = requests((200, 200, 200), config=config)
    check(got and all("hue" in r for r in got), "a Generic light: as before (it may have no white LEDs)")


def test_health():
    print("signal and overheating:")
    check(lights.describe_health("L930 1.2.3.4", lights.Health(-52)) == "L930 1.2.3.4: señal buena (−52 dBm)", "good")
    check("regular" in lights.describe_health("x", lights.Health(-65)) and
          "débil" in lights.describe_health("x", lights.Health(-80)), "fair and weak")
    saved, engine.HEALTH_POLL_S = engine.HEALTH_POLL_S, 0.6
    news = []
    try:
        with lamps(latency=0.05) as run:
            run.ctl.health_message.connect(lambda text, alert: news.append((text, alert)), fakes.DIRECT)
            run.wait_sends(1, STRIP, BULB)
            check(fakes.wait_until(lambda: Lamp.reads >= 6, 4), "read again every so often, with a still picture")
            Lamp.all[STRIP].update(overheated=True, rssi=-78)
            ok = fakes.wait_until(lambda: news and news[-1][1], 3)
            check(ok and "débil" in news[-1][0] and "sobrecalentada" in news[-1][0] and BULB in news[-1][0],
                  f"news reach the window ({news[-1:]})")
            time.sleep(1.5)
            told = run.events.find("sobrecalentando")
            check(len(told) == 1 and not told[0][2], "one notice, without a blocking window")
        with lamps(latency=0.05, settings_={"mode": "music"}) as run:
            check(fakes.wait_until(lambda: Lamp.reads >= 6, 6), "also when the lights are never still")
    finally:
        engine.HEALTH_POLL_S = saved
    Lamp.mute = True
    try:
        with lamps() as run:
            check(run.wait_sends(2, STRIP, BULB), "a light that tells nothing syncs all the same")
    finally:
        Lamp.mute = False


def test_window():
    print("window:")
    path = rel.use_config({"devices": fakes.CONFIG})
    app = gui.QApplication.instance()
    win = gui.MainWindow(engine.AmbilightController(), None)
    try:
        check(not win.stop_btn.isEnabled(), "Detener is off until something runs")
        win.controller.started.emit()
        win.controller.health_message.emit("L930 1.2.3.4: señal buena (−52 dBm)", False)
        check(win.stop_btn.isEnabled() and win.health_label.text(), "running: it can be pressed, and the signal shows")
        stops = []
        win.controller.stop = lambda join=False: (stops.append(join), win.controller.stopped.emit())
        win.stop_btn.click()
        check(stops == [False] and not win.stop_btn.isEnabled() and not win.health_label.text(), "pressing it stops the sync")
        win.max_slider.setValue(40)
        win.on_stop_box.setCurrentIndex(1)
        win.on_stop_box.activated.emit(1)
        win.whites_checkbox.setChecked(False)
        fakes.wait_until(lambda: app.processEvents() or settings.load_tuning()["max_brightness"] == 40.0, 2)
        ctl = engine.AmbilightController()
        check((ctl.max_brightness, ctl.on_stop, ctl.natural_whites) == (40.0, "restore", False),
              f"the new options are saved ({ctl.max_brightness}, {ctl.on_stop}, {ctl.natural_whites})")
        with open(path, "w") as f:
            json.dump({"tuning": {"max_brightness": 0, "on_stop": "explode", "natural_whites": "x"}}, f)
        t = settings.load_tuning()
        check((t["max_brightness"], t["on_stop"], t["natural_whites"]) == (10.0, "off", True),
              "nonsense in the file is corrected")
    finally:
        win.close()
        rel.use_config({"devices": fakes.CONFIG})


ENGLISH = re.compile(r"\b(the|and|your|with|this|not|off|start|stop|stopped|running|save|saved|cancel|delete|clear|"
                     r"display|black|bars|capture|smoothing|device|devices|find|search|credentials|quit|support|"
                     r"status|ready|left|right|top|bottom|map|zones|strip|custom|please|check|missing|yes)\b", re.IGNORECASE)


def visible_texts(root):
    """Every text a person can read in a window: labels, buttons, lists, menus and tooltips."""
    for w in (root, *root.findChildren(gui.QWidget)):
        for get in ("windowTitle", "text", "toolTip", "placeholderText", "title"):
            if hasattr(w, get):
                yield getattr(w, get)()
        if isinstance(w, gui.QComboBox):
            yield from (w.itemText(i) for i in range(w.count()))
        if isinstance(w, gui.QMenu):
            yield from (a.text() for a in w.actions())


def message_texts(path):
    """The fixed texts of a module's messages (status_message, message boxes, msg = ...)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            on_box = getattr(node.func.value, "id", "") == "QMessageBox"
            on_signal = getattr(node.func.value, "attr", "") in ("status_message", "capture_message", "health_message")
            if not (on_box or on_signal):
                continue
            parts = node.args
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if [getattr(t, "id", "") for t in targets] != ["msg"]:
                continue
            parts = [node.value]
        else:
            continue
        for part in parts:
            for sub in ast.walk(part):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    yield sub.value


def test_spanish():
    print("everything a person reads is in Spanish:")
    app = gui.QApplication.instance()
    win = gui.MainWindow(engine.AmbilightController(), None)
    tray = gui.TrayIcon(win.controller, win, gui.load_app_icon())
    zones_dialog = zones.ZoneMappingDialog("127.0.0.1", "L930", fakes.CONFIG[0]["mappings"], 50, win)
    try:
        for name, w in (("window", win), ("tray menu", tray._menu), ("bars dialog", gui.LetterboxDialog(parent=win)),
                        ("account dialog", gui.CredentialsDialog(win)), ("zones dialog", zones_dialog)):
            texts = {t for t in visible_texts(w) if t}
            bad = sorted(t for t in texts if ENGLISH.search(t))
            check(len(texts) > 3 and not bad, f"{name} ({len(texts)} texts) {bad or ''}")
        for name in ("engine.py", "gui.py", "zones.py"):
            texts = set(message_texts(os.path.join(ROOT, name)))
            bad = sorted(t for t in texts if ENGLISH.search(t))
            check(len(texts) > 5 and not bad, f"messages of {name} ({len(texts)} texts) {bad or ''}")
        gui.translate_qt(app)
        box = gui.QMessageBox(gui.QMessageBox.Icon.Question, "x", "x",
                              gui.QMessageBox.StandardButton.Yes | gui.QMessageBox.StandardButton.No)
        yes = box.button(gui.QMessageBox.StandardButton.Yes).text().replace("&", "")
        check(yes == "Sí", f"the buttons of the questions too ({yes})")

        # The device answers on another thread: its news must reach the dialog
        done = []
        zones_dialog._all_off = lambda: done.append(1)
        threading.Thread(target=lambda: zones_dialog._connected.emit("¡Conectada!", True)).start()
        fakes.wait_until(lambda: app.processEvents() or done, 2)
        check(done and zones_dialog._status.text() == "¡Conectada!", "the zones dialog says when the strip is connected")
    finally:
        tray.hide()
        zones_dialog.reject()
        win.close()


GROUPS = {"spanish": test_spanish, "instance": test_instance, "startup": test_startup, "ceiling": test_ceiling, "stop": test_stop,
          "whites": test_whites, "health": test_health, "window": test_window}


def main():
    settings.setup_logging()
    settings.log.setLevel(logging.WARNING)
    rel.use_config({"devices": fakes.CONFIG})
    os.environ["TAPO_USERNAME"], os.environ["TAPO_PASSWORD"] = "test@example.com", "test"
    app = gui.QApplication([])  # noqa: F841 - must stay alive during the checks
    for name in sys.argv[1:] or GROUPS:
        GROUPS[name]()
    print("\nAll everyday-use checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
