"""
Controller checks with fake Tapo devices (no network, real screen capture).

    python tools/test_controller.py          # shortened timeouts (~1 min)
    python tools/test_controller.py --full   # real 20 s thresholds

Covers: Start/Stop cycles leave no extra threads, stop(join=True) stays
bounded, one device going down is reported and reconnected while the others
keep going, all devices lost (a session refresh is not a successful send),
devices are switched off on Stop even if some hang or fail, old
tapo_devices.json formats still load, every device type connects with
tapo >= 0.9 (no ApiClient.generic()), and a device whose IP changed is found
again by its MAC (at start and while running). Timeouts are shortened for speed.
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QCoreApplication, Qt  # noqa: E402

import discovery  # noqa: E402
import engine  # noqa: E402
import settings  # noqa: E402

_failures = []
DIRECT = Qt.ConnectionType.DirectConnection


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        _failures.append(msg)


# -----------------------------
# Fake tapo API
# -----------------------------

class Network:
    def __init__(self):
        self.lock = threading.Lock()
        self.offline = set()     # IPs that refuse every request
        self.session_err = set()  # IPs whose sends fail with SessionTimeout
        self.hang_off = set()    # IPs whose off() never returns
        self.fail_off = set()    # IPs whose off() raises
        self.connects = {}       # ip -> handshake count
        self.sends = {}          # ip -> successful sends
        self.refreshes = {}      # ip -> refresh_session calls
        self.state = {}          # ip -> "on" / "off"
        self.macs = {}           # mac -> ip answered by the (fake) network search
        self.searches = 0

    def bump(self, table, ip):
        with self.lock:
            table[ip] = table.get(ip, 0) + 1

    def reset(self):
        self.__init__()


NET = Network()


class FakeTapoError(Exception):
    """Stands in for the plain Exception the tapo bindings raise."""


class FakeDevice:
    def __init__(self, ip):
        self.ip = ip

    async def _request(self):
        await asyncio.sleep(0.02)
        if self.ip in NET.offline:
            raise FakeTapoError(f"Connection refused ({self.ip})")

    async def on(self):
        await self._request()
        NET.state[self.ip] = "on"

    async def off(self):
        if self.ip in NET.hang_off:
            await asyncio.sleep(3600)
        if self.ip in NET.fail_off:
            raise FakeTapoError("off failed")
        await self._request()
        NET.state[self.ip] = "off"

    async def refresh_session(self):
        NET.bump(NET.refreshes, self.ip)

    async def set_segment_effect(self, effect):
        await self._send()

    async def set_lighting_effect(self, effect):
        await self._send()

    async def _send(self):
        await self._request()
        if self.ip in NET.session_err:
            raise FakeTapoError("SessionTimeout")
        NET.bump(NET.sends, self.ip)

    def set(self):
        dev = self

        class Builder:
            def hue_saturation(self, h, s):
                return self

            def brightness(self, b):
                return self

            async def send(self, _dev):
                await dev._send()

        return Builder()


class FakeClient:
    def __init__(self, *_args, **_kwargs):
        pass

    async def _connect(self, ip):
        await asyncio.sleep(0.02)
        NET.bump(NET.connects, ip)
        if ip in NET.offline:
            raise FakeTapoError(f"Connection refused ({ip})")
        return FakeDevice(ip)

    def __getattr__(self, name):
        if name in ("l920", "l930", "l530", "l535", "l630", "generic"):
            return self._connect
        raise AttributeError(name)


async def fake_discover(timeout_s=1):
    await asyncio.sleep(0.05)
    with NET.lock:
        NET.searches += 1
        macs = dict(NET.macs)
    return [discovery.FoundDevice(ip, "L930-5(EU)", mac, "SMART.TAPOBULB") for mac, ip in macs.items()]


# -----------------------------
# Helpers
# -----------------------------

STRIP = "10.0.0.30"
BULB = "10.0.0.40"
CONFIG = [
    {"ip": STRIP, "type": "L930", "mappings": [{"start": 0, "end": 49, "edge": "bottom"}], "edge": "all"},
    {"ip": BULB, "type": "L530", "mappings": [], "edge": "all"},
]


class Recorder(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class Events:
    def __init__(self, controller):
        self.lock = threading.Lock()
        self.messages = []
        self.stopped = 0
        controller.status_message.connect(self._on_status, DIRECT)
        controller.stopped.connect(self._on_stopped, DIRECT)

    def _on_status(self, msg, is_error):
        with self.lock:
            self.messages.append((time.monotonic(), msg, is_error))

    def _on_stopped(self):
        with self.lock:
            self.stopped += 1

    def find(self, text, since=0.0):
        with self.lock:
            return [m for m in self.messages if text in m[1] and m[0] >= since]


def wait_until(cond, timeout, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


def wait_idle(controller, timeout=15.0):
    return wait_until(lambda: not controller.is_busy(), timeout)


# -----------------------------
# Checks
# -----------------------------

def run_config_checks(tmp):
    print("config:")
    path = os.path.join(tmp, "cfg.json")
    settings.CONFIG_FILE = path

    with open(path, "w") as f:
        json.dump([{"ip": "1.2.3.4", "type": "L930", "position": "top"}, {"ip": "1.2.3.5"}], f)
    devices, monitor = settings.load_config()
    check(len(devices) == 2 and monitor == 0, "original flat-list format loads")
    check(devices[0]["mappings"] == [{"start": 0, "end": 49, "edge": "top"}], "old strip position -> mapping")
    check(devices[1]["type"] == "Generic" and devices[1]["edge"] == "all", "missing fields get defaults")

    with open(path, "w") as f:
        json.dump({"monitor": 1, "devices": [{"ip": "1.2.3.4", "type": "L530"}]}, f)
    devices, monitor = settings.load_config()
    check(monitor == 1 and devices[0]["ip"] == "1.2.3.4", "monitor + devices format loads")
    check(settings.load_show_stats() == settings.DEFAULT_CONFIG["show_stats"], "show_stats default")
    check(settings.load_letterbox() == settings.DEFAULT_CONFIG["letterbox"], "letterbox default (auto)")
    check(settings.load_capture() == settings.DEFAULT_CONFIG["capture"], "capture default")
    check(engine.load_tuning() == settings.DEFAULT_CONFIG["tuning"], "tuning defaults")

    settings.save_smoothing("high")
    with open(path) as f:
        data = json.load(f)
    check(data["monitor"] == 1 and len(data["devices"]) == 1 and data["tuning"]["smoothing"] == "high",
          "saving one key keeps the rest")
    settings.save_config(data["devices"], 0)
    with open(path) as f:
        data = json.load(f)
    check(data["tuning"]["smoothing"] == "high" and "letterbox" in data and "capture" in data,
          "save_config keeps tuning and writes every key")

    with open(path, "w") as f:
        f.write("{ not json")
    check(settings.load_config()[0][0]["ip"] == "1.2.3.4", "corrupt file -> its backup copy")
    os.remove(path + settings.BACKUP_SUFFIX)
    check(settings.load_config() == ([], 0), "corrupt file without a backup -> empty config")


def run_connect_checks():
    print("connect_device:")

    class ModernClient(FakeClient):
        """tapo >= 0.9: ApiClient.generic() no longer exists."""

        def __getattr__(self, name):
            if name == "generic":
                raise AttributeError(name)
            return super().__getattr__(name)

    NET.reset()
    for typ in ("L930", "L530", "Generic"):
        try:
            dev = asyncio.run(engine.connect_device(ModernClient(), typ, "10.0.0.50"))
            ok = isinstance(dev, FakeDevice)
        except Exception as e:
            ok = False
            print(f"       {typ}: {e!r}")
        check(ok, f"{typ} connects with a client without generic()")
    check(isinstance(asyncio.run(engine.connect_device(FakeClient(), "Generic", "10.0.0.51")), FakeDevice),
          "Generic connects on older tapo (generic() available)")


def run_cycle_checks(controller, events):
    print("start/stop cycles:")
    NET.reset()
    baseline = {t.ident for t in threading.enumerate()}
    worst = 0.0
    for i in range(10):
        controller.start(CONFIG, 0)
        time.sleep(0.2 + 0.1 * (i % 4))
        t0 = time.monotonic()
        controller.stop(join=True)
        worst = max(worst, time.monotonic() - t0)
    check(worst <= engine.STOP_JOIN_TIMEOUT_S + 0.3, f"stop(join=True) blocked at most {worst:.2f} s")
    check(wait_idle(controller), "worker finished after the last Stop")
    time.sleep(0.2)
    extra = [t.name for t in threading.enumerate() if t.ident not in baseline]
    check(not extra, f"no extra threads alive (extra: {extra})")
    check(NET.state.get(STRIP) == "off" and NET.state.get(BULB) == "off", "devices switched off after Stop")

    # Start right after Start (implicit stop) and Stop -> Start without waiting
    NET.reset()
    controller.start(CONFIG, 0)
    time.sleep(0.5)
    controller.start(CONFIG, 0)
    time.sleep(0.5)
    controller.stop()
    controller.start(CONFIG, 0)
    check(wait_until(lambda: NET.sends.get(STRIP, 0) > 0, 5), "restart without waiting keeps sending")
    controller.stop(join=True)
    check(wait_idle(controller), "worker finished after restart sequence")
    extra = [t.name for t in threading.enumerate() if t.ident not in baseline]
    check(not extra, f"no orphan threads after restarts (extra: {extra})")


def run_shutdown_checks(controller):
    print("shutdown with a hanging and a failing device:")
    NET.reset()
    NET.hang_off.add(STRIP)
    NET.fail_off.add("10.0.0.41")
    config = [*CONFIG, {"ip": "10.0.0.41", "type": "L530", "mappings": [], "edge": "all"}]
    controller.start(config, 0)
    wait_until(lambda: NET.sends.get(BULB, 0) > 0, 5)
    t0 = time.monotonic()
    controller.stop(join=True)
    check(time.monotonic() - t0 <= engine.STOP_JOIN_TIMEOUT_S + 0.3, "stop(join=True) bounded with a hanging off()")
    check(wait_until(lambda: not controller.is_busy(), engine.DEVICE_OFF_TIMEOUT_S + 6), "worker ends despite hang")
    check(NET.state.get(BULB) == "off", "healthy device still switched off")


def run_outage_checks(controller, events):
    print(f"one device down (DEVICE_LOST_S={engine.DEVICE_LOST_S}):")
    NET.reset()
    controller.start(CONFIG, 0)
    check(wait_until(lambda: NET.sends.get(BULB, 0) > 0 and NET.sends.get(STRIP, 0) > 0, 5), "both devices sending")
    t_down = time.monotonic()
    NET.offline.add(BULB)
    strip_before = NET.sends.get(STRIP, 0)
    ok = wait_until(lambda: events.find(f"Device {BULB} not responding", t_down), engine.DEVICE_LOST_S + 3)
    t_warn = time.monotonic() - t_down
    check(ok, f"'not responding' notice after {t_warn:.1f} s")
    hits = events.find(f"Device {BULB} not responding", t_down)
    check(bool(hits) and not hits[0][2], "notice is non-blocking (not an error)")
    connects_before = NET.connects.get(BULB, 0)
    time.sleep(3 * engine.DEVICE_RETRY_S + 0.5)
    retries = NET.connects.get(BULB, 0) - connects_before
    check(2 <= retries <= 4, f"reconnect attempts every {engine.DEVICE_RETRY_S} s ({retries} in {3 * engine.DEVICE_RETRY_S:.0f} s)")
    check(NET.sends.get(STRIP, 0) >= strip_before + 2, "the other device keeps being updated (keep-alive at least)")
    check(not events.find(f"Device {STRIP} not responding", t_down), "no notice for the healthy device")
    check(len(events.find(f"Device {BULB} not responding", t_down)) == 1, "notice shown once")
    check(controller.is_busy() and not events.find("lost control", t_down), "sync keeps running")

    t_up = time.monotonic()
    NET.offline.discard(BULB)
    bulb_before = NET.sends.get(BULB, 0)
    ok = wait_until(lambda: NET.sends.get(BULB, 0) > bulb_before, engine.DEVICE_RETRY_S + 2)
    check(ok, f"bulb reconnects by itself ({time.monotonic() - t_up:.1f} s)")
    check(wait_until(lambda: events.find(f"Device {BULB} reconnected", t_up), 1.0), "reconnected notice")
    controller.stop(join=True)
    wait_idle(controller)


def run_discovery_unit_checks():
    print("discovery parsing:")
    check(discovery.normalize_mac("aa:bb:cc:12:34:56") == "AA-BB-CC-12-34-56", "MAC with colons normalized")
    check(discovery.normalize_mac("AABBCC123456") == "AA-BB-CC-12-34-56", "bare MAC normalized")
    check(discovery.normalize_mac("nope") == "" and discovery.normalize_mac(None) == "", "invalid MAC -> ''")
    raw = {"error_code": 0, "result": {"device_model": "L930-5(EU)", "mac": "AA-BB-CC-12-34-56",
                                         "ip": "192.168.1.50", "device_type": "SMART.TAPOBULB"}}
    dev = discovery.parse_raw("192.168.1.50", raw)
    check(dev is not None and dev.ip == "192.168.1.50" and dev.mac == "AA-BB-CC-12-34-56", "raw answer parsed")
    check(dev.matches_type(settings.DEVICE_TYPES) == "L930", "model L930-5(EU) -> type L930")
    check(discovery.FoundDevice("1.1.1.1", "P110(EU)", "AA-BB-CC-DD-EE-FF", "").matches_type(settings.DEVICE_TYPES) is None,
          "unsupported model -> None")
    check(discovery.parse_raw("1.1.1.1", {"result": {"mac": "zz"}}) is None, "answer without valid MAC ignored")


def saved_devices():
    with open(settings.CONFIG_FILE) as f:
        return json.load(f)["devices"]


def run_moved_checks(controller, events):
    print("device with a new IP (followed by MAC):")
    mac = "AA-BB-CC-12-34-56"
    old_ip, new_ip, newer_ip = "10.0.0.31", "10.0.0.32", "10.0.0.33"
    moved = []
    controller.device_moved.connect(lambda m, ip: moved.append((m, ip)), DIRECT)
    cfg = [{"ip": old_ip, "type": "L930", "mac": mac,
            "mappings": [{"start": 0, "end": 49, "edge": "bottom"}], "edge": "all"}]
    with open(settings.CONFIG_FILE, "w") as f:
        json.dump({"monitor": 0, "devices": cfg, "show_stats": False, "capture": "gdi",
                   "letterbox": {"mode": "off"}}, f)

    # At start: the saved IP is dead, the search finds it elsewhere
    NET.reset()
    NET.offline.add(old_ip)
    NET.macs[mac] = new_ip
    t0 = time.monotonic()
    controller.start(settings.load_config()[0], 0)
    check(wait_until(lambda: NET.sends.get(new_ip, 0) > 0, 8), "connects at the new IP at start")
    check(saved_devices()[0]["ip"] == new_ip and saved_devices()[0]["mac"] == mac, "new IP saved, MAC kept")
    check((mac, new_ip) in moved, "UI told about the new IP")
    check(bool(events.find(f"new IP {new_ip}", t0)), "status message names the new IP")

    # While running: it moves again
    t1 = time.monotonic()
    NET.offline.add(new_ip)
    NET.macs[mac] = newer_ip
    ok = wait_until(lambda: NET.sends.get(newer_ip, 0) > 0, 6 * engine.DEVICE_RETRY_S + 4)
    check(ok, f"follows it to {newer_ip} while running ({time.monotonic() - t1:.1f} s)")
    check(saved_devices()[0]["ip"] == newer_ip, "second new IP saved")
    check(NET.searches <= 6, f"network searched sparingly ({NET.searches} searches)")
    controller.stop(join=True)
    wait_idle(controller)

    # A device saved without MAC learns it from the search
    print("MAC learned for a device saved by IP:")
    with open(settings.CONFIG_FILE, "w") as f:
        json.dump({"monitor": 0, "devices": [dict(cfg[0], ip=STRIP, mac=None)], "show_stats": False,
                   "capture": "gdi", "letterbox": {"mode": "off"}}, f)
    NET.reset()
    NET.macs[mac] = STRIP
    controller.start(settings.load_config()[0], 0)
    check(wait_until(lambda: NET.sends.get(STRIP, 0) > 0, 5), "device at its saved IP works")
    check(wait_until(lambda: saved_devices()[0].get("mac") == mac, 3), "its MAC is saved for next time")
    controller.stop(join=True)
    wait_idle(controller)


def run_all_lost_checks(controller, events, session_only):
    label = "session errors only (refresh_session ok)" if session_only else "all devices offline"
    print(f"all devices lost, {label} (ALL_DEVICES_LOST_S={engine.ALL_DEVICES_LOST_S}):")
    NET.reset()
    controller.start(CONFIG, 0)
    wait_until(lambda: NET.sends.get(BULB, 0) > 0 and NET.sends.get(STRIP, 0) > 0, 5)
    t_down = time.monotonic()
    target = NET.session_err if session_only else NET.offline
    target.update({STRIP, BULB})
    ok = wait_until(lambda: events.find("TapsyncSHP lost control of all devices", t_down), engine.ALL_DEVICES_LOST_S + 3)
    check(ok, f"lost-control error after {time.monotonic() - t_down:.1f} s")
    hits = events.find("TapsyncSHP lost control of all devices", t_down)
    check(bool(hits) and hits[0][2], "lost-control message is an error popup")
    if session_only:
        check(NET.refreshes.get(STRIP, 0) > 0, "refresh_session was called (and did not count as success)")
    check(wait_idle(controller, 10), "worker stopped by itself")


def main():
    QCoreApplication(sys.argv)
    tmp = tempfile.mkdtemp(prefix="tapsyncshp-test-")
    settings.setup_logging()
    recorder = Recorder()
    settings.log.addHandler(recorder)

    run_config_checks(tmp)
    run_connect_checks()
    run_discovery_unit_checks()
    recorder.records.clear()  # the corrupt-file check warns on purpose

    # Isolated config (GDI capture keeps the producer running on a static screen)
    settings.CONFIG_FILE = os.path.join(tmp, "tapo_devices.json")
    with open(settings.CONFIG_FILE, "w") as f:
        json.dump({"monitor": 0, "devices": CONFIG, "show_stats": False, "capture": "gdi",
                   "letterbox": {"mode": "off"}}, f)
    os.environ["TAPO_USERNAME"] = os.environ.get("TAPO_USERNAME") or "test@example.com"
    os.environ["TAPO_PASSWORD"] = os.environ.get("TAPO_PASSWORD") or "test"
    engine.ApiClient = FakeClient
    engine.discover_devices = fake_discover
    engine.DISCOVERY_MIN_GAP_S = 1.0
    if "--full" not in sys.argv:  # --full keeps the real 20 s thresholds
        engine.DEVICE_LOST_S = 3.0
        engine.ALL_DEVICES_LOST_S = 5.0

    controller = engine.AmbilightController()
    events = Events(controller)

    run_cycle_checks(controller, events)
    unexpected = [r.getMessage() for r in recorder.records]
    check(not unexpected, f"no warnings/errors logged during cycles ({unexpected[:3]})")

    run_shutdown_checks(controller)
    run_outage_checks(controller, events)
    run_all_lost_checks(controller, events, session_only=False)
    run_all_lost_checks(controller, events, session_only=True)
    run_moved_checks(controller, events)

    if _failures:
        print(f"\n{len(_failures)} check(s) FAILED")
        sys.exit(1)
    print("\nAll controller checks passed")


if __name__ == "__main__":
    main()
