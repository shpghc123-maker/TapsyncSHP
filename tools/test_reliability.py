"""
Everyday-reliability checks (fake lights and screen, no hardware, no network).

    python tools/test_reliability.py                  # everything
    python tools/test_reliability.py suspend config   # only some groups

Covers: the sync survives the PC being suspended, "Agregar luz" adds an empty
row, tapo_devices.json survives interrupted / damaged / simultaneous writes,
lights that are off when the sync starts join later (but a rejected login is
not retried), any password can be saved, discovery problems reach the log, and
the screen is not captured in the Christmas mode.
"""

import asyncio
import contextlib
import logging
import os
import sys
import tempfile
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402
import test_controller as fakes  # noqa: E402

import discovery  # noqa: E402
import engine  # noqa: E402
import gui  # noqa: E402
import settings  # noqa: E402

NET, STRIP, BULB = fakes.NET, fakes.STRIP, fakes.BULB
MAC = "AA-BB-CC-12-34-56"
LOST = "perdió el control de todas las luces"
NONE_CONNECTED = "No se conectó ninguna luz"
failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


# -----------------------------
# Fakes: a strip as slow as an L930, a screen of one color, a clock that can jump
# -----------------------------

class Light(fakes.FakeDevice):
    """Takes ``latency`` per write and remembers the colors it was sent."""
    latency = 0.02
    sent = []     # noqa: RUF012 - shared on purpose, cleared by syncing()

    async def _request(self):
        await asyncio.sleep(self.latency)
        if self.ip in NET.offline:
            raise fakes.FakeTapoError(f"Connection refused ({self.ip})")

    async def set_segment_effect(self, effect):
        await self._send()
        Light.sent.append([tuple(st[:3]) for st in effect.states])


class Client(fakes.FakeClient):
    logins = []         # noqa: RUF012 - (email, password) of every client created
    rejected = False    # wrong password: what tapo raises then

    def __init__(self, email, password):
        Client.logins.append((email, password))

    async def _connect(self, ip):
        await super()._connect(ip)
        if Client.rejected:
            raise fakes.FakeTapoError('Tapo(Unauthorized { kind: "HASH_MISMATCH", description: "..." })')
        return Light(ip)


class Screen:
    """Capture backend showing one color; counts the grabs."""
    name, fallback_reason, retry_dxgi, last_wait_s = "gdi", None, False, 0.0
    color, grabs = (0, 0, 255), 0
    static = False      # like DXGI on a still desktop: only the first grab brings an image

    def __init__(self):
        self.first = True

    def grab(self, timeout_ms=0):
        Screen.grabs += 1
        if Screen.static and not self.first:
            time.sleep(0.01)
            return None
        self.first = False
        return np.full((180, 320, 3), Screen.color, np.uint8)

    def close(self):
        pass


class Clock:
    """The engine's ``time`` module, with a perf_counter that can jump like after a suspend
    (on Windows it keeps counting while the PC sleeps)."""

    def __init__(self):
        self.skipped = 0.0
        self.module = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("__")})
        self.module.perf_counter = lambda: time.perf_counter() + self.skipped


class syncing:
    """A controller syncing the fake strip and bulb; stops it and restores the engine on exit."""

    def __init__(self, offline=(), latency=0.02, lost_s=None, mode=None, config=None, patient=False):
        self.offline, self.latency, self.lost_s, self.mode = offline, latency, lost_s, mode
        self.start_args = {"patient": True} if patient else {}
        self.config = [dict(d) for d in (config or fakes.CONFIG)]

    def __enter__(self):
        names = ("ApiClient", "discover_devices", "time", "ALL_DEVICES_LOST_S", "DEVICE_LOST_S", "DEVICE_RETRY_S")
        self._saved = {n: getattr(engine, n) for n in names}
        self._create = settings.capture.create_capture
        NET.reset()
        NET.offline.update(self.offline)
        Light.latency = self.latency
        Light.sent = []
        Screen.grabs = 0
        engine.ApiClient, engine.discover_devices = Client, fakes.fake_discover
        engine.DEVICE_RETRY_S = 0.5
        if self.lost_s:
            engine.ALL_DEVICES_LOST_S = engine.DEVICE_LOST_S = self.lost_s
        self.clock = Clock()
        engine.time = self.clock.module
        settings.capture.create_capture = lambda *_: Screen()
        self.ctl = engine.AmbilightController()
        if self.mode:
            self.ctl.set_mode(self.mode)
        self.events = fakes.Events(self.ctl)
        self.ctl.start(self.config, 0, **self.start_args)
        return self

    def __exit__(self, *_):
        self.ctl.stop(join=True)
        fakes.wait_idle(self.ctl)
        for name, value in self._saved.items():
            setattr(engine, name, value)
        settings.capture.create_capture = self._create

    def sends(self, *ips):
        return min(NET.sends.get(ip, 0) for ip in ips)

    def wait_sends(self, more, *ips, timeout=6.0):
        """True once every ip took ``more`` further writes."""
        goal = {ip: NET.sends.get(ip, 0) + more for ip in ips}
        return fakes.wait_until(lambda: all(NET.sends.get(ip, 0) >= n for ip, n in goal.items()), timeout)


class Log(logging.Handler):
    """Collects what reaches the app's log (the same logger the exe writes to its file)."""

    def __init__(self, level=logging.WARNING):
        super().__init__(level)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def __enter__(self):
        settings.log.addHandler(self)
        return self

    def __exit__(self, *_):
        settings.log.removeHandler(self)


def use_config(data):
    """Point the app at a fresh config file holding ``data``; returns its path."""
    settings.CONFIG_FILE = os.path.join(tempfile.mkdtemp(prefix="tapsyncshp-test-"), "tapo_devices.json")
    settings.save_config(data.get("devices", []), data.get("monitor", 0), False, {"mode": "off"}, "gdi")
    if data.get("zone_profiles"):
        settings.save_zone_profiles(data["zone_profiles"])
    return settings.CONFIG_FILE


# -----------------------------
# Checks
# -----------------------------

def test_suspend():
    print("PC suspended while syncing (lights need 0.25 s per write):")
    with syncing(latency=0.25) as run:
        run.wait_sends(2, STRIP, BULB)
        run.clock.skipped += 3600.0
        ok = run.wait_sends(2, STRIP, BULB)
        check(ok and run.ctl.is_busy(), "keeps syncing after waking up")
        check(not run.events.find(LOST), "no 'lost control' error")

    with syncing(latency=0.25, lost_s=4.0) as run:
        run.wait_sends(2, STRIP, BULB)
        NET.offline.update({STRIP, BULB})       # the Wi-Fi takes a moment to come back
        run.clock.skipped += 3600.0
        time.sleep(1.5)
        NET.offline.clear()
        check(run.wait_sends(2, STRIP, BULB), "recovers when the Wi-Fi is back a moment later")

    with syncing(latency=0.25, lost_s=2.0) as run:
        run.wait_sends(2, STRIP, BULB)
        NET.offline.update({STRIP, BULB})
        run.clock.skipped += 3600.0
        check(fakes.wait_until(lambda: run.events.find(LOST), 6), "lights that never come back are still reported")


def test_add_device():
    print("Agregar luz button:")
    use_config({"devices": fakes.CONFIG[:1]})
    app = gui.QApplication.instance()
    monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2
    saved = gui.mss
    gui.mss = types.SimpleNamespace(mss=lambda: contextlib.nullcontext(types.SimpleNamespace(monitors=monitors)))
    try:
        win = gui.MainWindow(engine.AmbilightController(), None)
        before = win.rows.count()
        next(b for b in win.findChildren(gui.QPushButton) if b.text() == "Agregar luz").click()
        row = win.rows.itemAt(win.rows.count() - 1).widget()
        check(win.rows.count() == before + 1, "adds one row")
        check(row.ip_box.text() == "", f"its IP is empty (got {row.ip_box.text()!r})")
        win.close()
        app.processEvents()
    finally:
        gui.mss = saved


def test_config():
    print("tapo_devices.json:")
    devices = [{"ip": "10.0.0.5", "type": "L930", "mac": MAC, "edge": "all",
                "mappings": [{"start": 0, "end": 49, "edge": "bottom"}]}]
    data = {"devices": devices, "monitor": 1, "zone_profiles": {"living": {"type": "L930", "mappings": []}}}

    def intact():
        return settings.load_config() == (devices, 1) and list(settings.load_zone_profiles()) == ["living"]

    path = use_config(data)
    try:
        settings._update_config_key("broken", object())     # cannot be saved: fails half way
    except TypeError:
        pass
    check(intact(), "a write that fails half way leaves the file as it was")

    path = use_config(data)
    with open(path) as f:
        text = f.read()
    with open(path, "w") as f:
        f.write(text[:len(text) // 2])
    with Log() as log:
        check(intact(), "a damaged file is recovered (devices, display and zone profiles)")
        check(any("tapo_devices.json" in ln for ln in log.lines), "and the log says so")
    settings.save_tuning_key("min_brightness", 10.0)
    check(intact() and settings.load_tuning()["min_brightness"] == 10.0, "saving an option then keeps everything")

    # The GUI saves options while the sync thread saves a new IP
    use_config(data)
    stop, bad = threading.Event(), []

    def reader():
        while not stop.is_set():
            if len(settings.load_config()[0]) != 1:
                bad.append(1)

    def writer(save):
        for i in range(40):
            save(i)

    watch = threading.Thread(target=reader)
    jobs = [threading.Thread(target=writer, args=(save,)) for save in (
        lambda i: settings.save_tuning_key("dark_boost", float(i)),
        lambda i: settings.save_show_stats(i % 2 == 0),
        lambda i: settings.update_device_address(MAC, f"10.0.0.{i + 10}"))]
    with Log() as log:
        for t in (watch, *jobs):
            t.start()
        for t in jobs:
            t.join()
        stop.set()
        watch.join()
    check(not bad and not log.lines, f"never seen half written by another thread ({len(bad)} times)")
    check(settings.load_config()[0][0]["ip"] == "10.0.0.49" and settings.load_tuning()["dark_boost"] == 39.0
          and settings.load_show_stats() is False, "simultaneous saves do not undo each other")

    # On Windows an antivirus or indexer can hold the file open for a moment
    use_config(data)
    real, busy = os.replace, [2]

    def replace(src, dst):
        if busy[0]:
            busy[0] -= 1
            raise PermissionError(13, "in use")
        real(src, dst)

    settings.os.replace = replace
    try:
        settings.save_tuning_key("dark_boost", 33.0)
    except PermissionError:
        pass
    finally:
        settings.os.replace = real
    check(busy[0] == 0 and settings.load_tuning()["dark_boost"] == 33.0, "a file in use for a moment is retried")

    # ... or for as long as it likes (an editor, a sync program): saving must still work
    def never(_src, _dst):
        raise PermissionError(13, "in use")

    path = use_config(data)
    settings.os.replace = never
    try:
        settings.save_tuning_key("dark_boost", 44.0)
        saved = settings.load_tuning()["dark_boost"] == 44.0
    except PermissionError:
        saved = False
    finally:
        settings.os.replace = real
    check(saved and intact(), "a file that stays in use is saved all the same")
    with open(path):     # the real thing: only Windows refuses to replace it
        settings.save_tuning_key("dark_boost", 55.0)
    check(settings.load_tuning()["dark_boost"] == 55.0 and intact(), "also with the file really open elsewhere")
    left = sorted(os.listdir(os.path.dirname(settings.CONFIG_FILE)))
    check(left == ["tapo_devices.json", "tapo_devices.json.bak"], f"no temporary files left behind ({left})")


def test_startup():
    print("lights that do not answer when the sync starts:")
    with Log() as log, syncing(offline={BULB}) as run:
        check(run.wait_sends(2, STRIP), "the others start at once")
        check(not [m for m in run.events.messages if m[2]], "no blocking error for the missing one")
        run.ctl.stop(join=True)
        fakes.wait_idle(run.ctl)
        check(not [ln for ln in log.lines if "turn off" in ln], "Stop does not try to switch it off")

    with syncing(offline={BULB}) as run:
        run.wait_sends(2, STRIP)
        NET.offline.clear()
        check(run.wait_sends(2, BULB), "it joins by itself when it is back")

    with syncing(offline={STRIP, BULB}) as run:
        time.sleep(1.0)
        NET.offline.clear()
        check(run.wait_sends(2, STRIP, BULB), "all of them unreachable (Wi-Fi not ready yet): they join too")

    with syncing(offline={STRIP, BULB}, lost_s=2.0) as run:
        ok = fakes.wait_until(lambda: run.events.find(NONE_CONNECTED), 6)
        errors = [m for m in run.events.messages if m[2]]
        check(ok and len(errors) == 1 and STRIP in errors[0][1] and BULB in errors[0][1],
              "none ever answers: one error naming them")
        check(fakes.wait_idle(run.ctl, 5), "and the sync stops")

    Client.rejected = True
    try:
        with syncing() as run:
            ok = fakes.wait_until(lambda: run.events.find(NONE_CONNECTED), 2)
            fakes.wait_idle(run.ctl, 3)
            time.sleep(1.2)
            check(ok and NET.connects == {STRIP: 1, BULB: 1},
                  f"wrong password: error at once, login not retried (tries: {NET.connects})")
    finally:
        Client.rejected = False


def test_credentials():
    print("passwords:")
    folder = tempfile.mkdtemp(prefix="tapsyncshp-test-")
    saved = settings._runtime_path, {k: os.environ.get(k) for k in ("TAPO_USERNAME", "TAPO_PASSWORD")}
    settings._runtime_path = lambda name: os.path.join(folder, name)
    os.environ["SOMEVAR"] = "expanded"
    try:
        passwords = ["simple123", "with #hash", "a#b", "'quoted'", '"double"', 'half"', "it's", "${SOMEVAR}", "$x",
                     "back\\slash", "ends\\", "\\'", "ñandú €", "a=b", "# start", "in  side"]
        bad = []
        for password in passwords:
            settings.write_env_file("user@example.com", password)
            if settings.get_credentials() != ("user@example.com", password):
                bad.append(password)
        check(not bad, f"{len(passwords)} passwords with special characters are kept (wrong: {bad})")

        tricky = "p${SOMEVAR} #1'\\"
        settings.write_env_file("user@example.com", tricky)
        Client.logins.clear()
        with syncing() as run:
            run.wait_sends(1, STRIP)
        check(Client.logins == [("user@example.com", tricky)], f"the lights get exactly that password ({Client.logins})")

        with open(os.path.join(folder, ".env"), "w", encoding="utf-8") as f:
            f.write("TAPO_USERNAME=old@example.com\nTAPO_PASSWORD=saved-by-6.0\n")
        with syncing() as run:
            run.wait_sends(1, STRIP)
        check(Client.logins[-1] == ("old@example.com", "saved-by-6.0"), "a .env from an older version still works")
    finally:
        settings._runtime_path = saved[0]
        for key, value in saved[1].items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value
        del os.environ["SOMEVAR"]


def test_discovery_log():
    print("network search problems:")

    class Broken:
        @staticmethod
        async def discover_devices_raw(*_):
            raise OSError("network is down")

    saved, discovery.ApiClient = discovery.ApiClient, Broken
    try:
        with Log() as log:
            found = discovery.discover_sync(1)
    finally:
        discovery.ApiClient = saved
    check(found == [] and any("network is down" in ln for ln in log.lines), f"are written to the app's log ({log.lines})")


def test_christmas():
    print("Christmas mode does not need the screen:")
    with syncing(mode=engine.MODE_XMAS) as run:
        check(run.wait_sends(5, STRIP), "the lights are animated")
        check(Screen.grabs == 0, f"started in this mode, the screen is never captured ({Screen.grabs} grabs)")

    for static in (False, True):
        Screen.static = static
        try:
            with syncing() as run:
                run.wait_sends(2, STRIP)
                run.ctl.set_mode(engine.MODE_XMAS)
                time.sleep(0.3)
                grabs = Screen.grabs
                Screen.color = (0, 255, 0)
                check(run.wait_sends(5, STRIP) and Screen.grabs == grabs,
                      f"switching to it pauses the capture ({Screen.grabs - grabs} grabs)")
                seen = len(Light.sent)
                Screen.color = (255, 0, 0) if not static else (0, 0, 255)
                hue = 0 if not static else 240
                run.ctl.set_mode(engine.MODE_VIDEO)
                run.wait_sends(2, STRIP)
                after = Light.sent[seen + 1:]     # the write in flight may still be a Christmas one
                hues = {st[0][0] for st in after}
                check(after and hues <= {hue, 359 if hue == 0 else hue} and Screen.grabs > grabs,
                      f"back to the screen: only its current color is sent (still picture: {static}, hues {hues})")
        finally:
            Screen.static, Screen.color = False, (0, 0, 255)

    with syncing(mode=engine.MODE_XMAS) as run:
        run.wait_sends(2, STRIP)
        seen = len(Light.sent)
        run.ctl.set_mode(engine.MODE_VIDEO)
        run.wait_sends(1, STRIP)
        time.sleep(0.3)
        hues = {st[0][0] for st in Light.sent[seen + 1:]}
        check(hues == {240}, f"started in Christmas, then the screen: no black flash in between (hues {hues})")


GROUPS = {"suspend": test_suspend, "add_device": test_add_device, "config": test_config, "startup": test_startup,
          "credentials": test_credentials, "discovery": test_discovery_log, "christmas": test_christmas}


def main():
    settings.setup_logging()
    settings.log.setLevel(logging.WARNING)
    use_config({"devices": fakes.CONFIG})
    os.environ["TAPO_USERNAME"], os.environ["TAPO_PASSWORD"] = "test@example.com", "test"
    app = gui.QApplication([])  # noqa: F841 - must stay alive during the checks
    for name in sys.argv[1:] or GROUPS:
        GROUPS[name]()
    print("\nAll reliability checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
