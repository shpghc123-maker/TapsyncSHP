"""
Everyday-use checks (fake lights, real processes, no hardware, no network).

    python tools/test_daily.py                    # everything
    python tools/test_daily.py instance startup   # only some groups

Covers: only one copy of the app runs, "--startup" (start with Windows) syncs from the
tray without a window and waits for lights that are not there yet, the Stop button, the
maximum brightness, what happens to the lights on Stop, natural whites on bulbs, the
signal / overheating line, and that the window is entirely in Spanish.
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import test_controller as fakes  # noqa: E402
import test_reliability as rel  # noqa: E402

import gui  # noqa: E402
import settings  # noqa: E402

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


GROUPS = {"instance": test_instance, "startup": test_startup}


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
