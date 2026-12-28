"""
Checks for shrinking the picture on the graphics card (gpu.py).

    python tools/test_capture.py          # Direct3D in software: no screen, no graphics card needed
    python tools/test_capture.py --live   # also the real card and the real desktop, shrunk and
                                          # whole: same colors? how long does each frame take?
                                          # (about 45 s, with the monitor on)

Exit code 0 when everything passes.
"""

import colorsys
import ctypes
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import capture  # noqa: E402
import color  # noqa: E402
import gpu  # noqa: E402
import hdr  # noqa: E402
import letterbox  # noqa: E402

failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def picture(h, w):
    """Something like a film frame: soft color gradients, a bright object and fine texture."""
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    img = np.stack([127 + 120 * np.sin(x / w * 5), 127 + 120 * np.sin(y / h * 4 + 1), 255 * x / w], axis=-1)
    img[h // 3:h // 2, w // 4:w // 3] = (250, 120, 20)
    img += np.random.default_rng(3).integers(-8, 9, (h, w, 1))
    return np.clip(img, 0, 255).astype(np.uint8)


def reduced(img, scale=1):
    """The grid of cells the lights' colors come from."""
    plan = color.SamplingPlan(img.shape, [], downsample=color.factor_for_scaled(*img.shape[:2], scale))
    return plan.reduce(img)


def test_sizes():
    print("sizes:")
    for w, h in ((1920, 1080), (2560, 1440), (3840, 2160), (3440, 1440), (5120, 1440), (1080, 1920), (1366, 768),
                 (1280, 720), (1920, 1200)):
        level = gpu.shrink_level(w, h)
        small = np.zeros((h >> level, w >> level, 3), np.uint8)
        full = np.zeros((h, w, 3), np.uint8)
        a, b = reduced(full).shape, reduced(small, 1 << level).shape
        check(level > 0 and 0.75 <= b[0] / a[0] <= 1.3 and 0.75 <= b[1] / a[1] <= 1.3,
              f"{w}x{h} -> {small.shape[1]}x{small.shape[0]}, color grid {b[1]}x{b[0]} (was {a[1]}x{a[0]})")


def halved(img, times):
    """What the card does: each pixel is the mean of the 2 x 2 under it, ``times`` times."""
    for _ in range(times):
        h, w = img.shape[0] // 2 * 2, img.shape[1] // 2 * 2
        a = img[:h, :w].astype(np.uint16)
        img = ((a[::2, ::2] + a[1::2, ::2] + a[::2, 1::2] + a[1::2, 1::2] + 2) // 4).astype(np.uint8)
    return img


def as_rgb(c):
    """(hue, saturation, brightness, kelvin) of a light -> RGB 0-255."""
    return 255 * np.array(colorsys.hsv_to_rgb((c[0] % 360) / 360, min(c[1], 100) / 100, min(c[2], 100) / 100))


def test_lights():
    print("the color each light gets, from the whole picture and from the small one:")
    edges = ("bottom", "right", "top", "left", "center", *(f"col{i}" for i in range(1, 13)))
    groups = tuple((e, list(range(i * 4, i * 4 + 4)), False) for i, e in enumerate(edges))
    plans = [color.DevicePlan(0, len(edges) * 4, groups, "all"), color.DevicePlan(1, 1, None, "all")]
    for w, h in ((1920, 1080), (2560, 1440), (1366, 768), (5120, 1440), (3840, 2160), (3440, 1440)):
        level = gpu.shrink_level(w, h)
        # 25-pixel cells (4K, 3440x1440) cannot be had by halving: those screens get the cells of
        # one half their size (4K those of 1080p), so that is what they are compared with
        half = color.reduction_factor(h, w) == 5
        for bars in (0.0, 0.128):
            out = []
            for div, scale in ((2 if half else 1, 1), (1, 1 << level)):
                pic = picture(h // div, w // div)
                t = round(bars * len(pic))
                if t:
                    pic[:t] = pic[-t:] = 0
                if scale > 1:
                    pic = halved(pic, level)
                ph, pw = pic.shape[:2]
                ct, cb, cl, cr = letterbox.crop_px((bars, bars, 0, 0), pw, ph)
                pic = pic[ct:ph - cb, cl:pw - cr]
                plan = color.SamplingPlan(pic.shape, plans, downsample=color.factor_for_scaled(ph, pw, scale))
                colors = plan.compute(pic, 0, 0.0)
                out.append(np.array([as_rgb(c) for c in (*colors.seg_colors[0], colors.bulb_colors[1])]))
            diff = np.abs(out[0] - out[1])
            # A light right on the edge of an object may change when the cells move by one row
            # (the orange object ends exactly on the center line): a couple at most
            moved = int((diff.max(axis=1) > 25).sum())
            check(diff.mean() < 3 and moved <= 2,
                  f"{w}x{h}{f' (as {w // 2}x{h // 2})' if half else ''}{' with black bars' if bars else ''}: "
                  f"mean difference {diff.mean():.2f}, "
                  f"worst {diff.max():.1f} / 255 ({moved} of {len(diff)} lights clearly different)")


def sync(shrink, seconds=4.0):
    """The app syncing a film with black bars, shown whole or shrunk (after a black start, as when
    the card's result cannot be checked yet): (texts about the bars, last colors sent)."""
    from PyQt6.QtCore import Qt

    import engine
    import gui
    import settings

    whole = picture(1080, 1920)
    whole[:138] = whole[-138:] = 0
    small, black = halved(whole, 2), np.zeros_like(whole)
    texts, sent, errors = [], [], []

    class Cap:
        name, fallback_reason, retry_dxgi, output_info, hdr = "dxgi", None, False, "fake", False
        scale, last_wait_s, t0 = 1, 0.0, time.perf_counter()

        def grab(self, _timeout_ms=0):
            if time.perf_counter() - self.t0 < 0.5:
                return black
            self.scale = 4 if shrink else 1
            return small if shrink else whole

        def size(self):
            return 1920, 1080

        def close(self):
            pass

    class Strip:
        async def on(self):
            pass

        off = refresh_session = on

        async def set_segment_effect(self, effect):
            sent.append(np.array([as_rgb(st) for st in effect.states]))

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return Strip()

    mapping = [{"start": 0, "end": 19, "edge": "bottom"}, {"start": 20, "end": 29, "edge": "right"},
               {"start": 30, "end": 49, "edge": "top"}]
    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: dict(settings.DEFAULT_TUNING)
    app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
    try:
        ctl = engine.AmbilightController()
        ctl.crop_message.connect(texts.append, Qt.ConnectionType.DirectConnection)
        ctl.status_message.connect(lambda t, bad: errors.append(t) if bad else None, Qt.ConnectionType.DirectConnection)
        ctl.set_letterbox({"mode": letterbox.MODE_AUTO})
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all", "mappings": mapping}])
        time.sleep(seconds)
        colors = sent[-1] if sent else None
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
    return texts, colors, errors


def test_app():
    print("the app, with whole and with shrunk pictures:")
    (texts0, colors0, errors0), (texts1, colors1, errors1) = sync(False), sync(True)
    check(not errors0 and not errors1 and colors0 is not None and colors1 is not None, "both sync, with no errors")
    check(texts0[-1] == texts1[-1] and "12.8 %" in texts1[-1], f"the same black bars are found ({texts1[-1].split('%')[0]}%)")
    diff = np.abs(colors0 - colors1)
    check(diff.mean() < 3 and (diff.max(axis=1) > 25).sum() <= 2,
          f"the strip gets the same colors (mean difference {diff.mean():.2f}, worst {diff.max():.1f} / 255)")


def test_errors():
    print("a card that cannot do it:")

    def broken(*_):
        raise OSError("not supported")

    cap = capture.DxgiCapture()
    cap._shrinker = object()
    check(cap._on_card(broken) is None and cap._shrinker is None, "an error at the start: whole pictures from then on")
    cap._trusted = True
    try:
        cap._on_card(broken)
        check(False, "a later error is a capture error")
    except OSError:
        check(True, "a later error is a capture error (the engine opens the capture again)")


class _SubresourceData(ctypes.Structure):
    _fields_ = [("mem", ctypes.c_void_p), ("pitch", ctypes.c_uint), ("slice", ctypes.c_uint)]


CARD, SOFTWARE = 1, 5   # D3D_DRIVER_TYPE_HARDWARE, _WARP


def open_device(lib, kind):
    device = ctypes.POINTER(lib.d3d11.ID3D11Device)()
    context = ctypes.POINTER(lib.d3d11.ID3D11DeviceContext)()
    hr = ctypes.windll.d3d11.D3D11CreateDevice(None, kind, None, 0, None, 0, 7, ctypes.byref(device), None,
                                               ctypes.byref(context))
    if hr:
        raise OSError(f"Direct3D did not open ({hr & 0xffffffff:#x})")
    return device, context


def upload(lib, device, frame, dxgi_format):
    desc = lib.d3d11.D3D11_TEXTURE2D_DESC()
    desc.Height, desc.Width = frame.shape[:2]
    desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1
    desc.Format = dxgi_format
    data = _SubresourceData(frame.ctypes.data, frame.strides[0], 0)
    out = ctypes.POINTER(lib.d3d11.ID3D11Texture2D)()
    device.CreateTexture2D(ctypes.byref(desc), ctypes.byref(data), ctypes.byref(out))
    return out


def test_shrink():
    print("shrinking (Direct3D in software):")
    lib = capture._load_dxgi()
    if lib is None:
        print("  --   skipped: no DXGI library here")
        return
    device, context = open_device(lib, SOFTWARE)
    for w, h in ((1920, 1080), (3840, 2160), (1366, 768)):
        rgb = picture(h, w)
        bgra = np.dstack([rgb[..., ::-1], np.full((h, w), 255, np.uint8)])
        shrinker = gpu.MipShrinker(lib.d3d11, lib.dxgi, device, context, w, h, hdr.DXGI_FORMAT_B8G8R8A8_UNORM, np.uint8)
        shrinker.submit(upload(lib, device, bgra, hdr.DXGI_FORMAT_B8G8R8A8_UNORM))
        small = shrinker.read()
        check(gpu.same_picture(bgra, small) is True, f"{w}x{h}: the same picture, {shrinker.scale} times smaller")
        a, b = reduced(rgb), reduced(small[..., 2::-1], shrinker.scale)
        if a.shape == b.shape:
            diff = np.abs(a - b)
            check(diff.mean() < 2.5, f"{w}x{h}: same colors for the lights (mean difference {diff.mean():.2f} / 255)")
        wrong = np.roll(small, small.shape[1] // 2, axis=1)
        check(gpu.same_picture(bgra, wrong) is False and gpu.same_picture(bgra, small * 0) is False,
              f"{w}x{h}: a wrong or black result is noticed")
    check(gpu.same_picture(bgra // 40, small // 40) is None, "a black screen proves nothing: undecided")

    # A page full of text, the hardest to compare: thousands of black and white specks
    page = np.repeat(np.random.default_rng(5).integers(0, 2, (1080, 1920, 1), np.uint8) * 255, 4, axis=2)
    shrinker = gpu.MipShrinker(lib.d3d11, lib.dxgi, device, context, 1920, 1080, hdr.DXGI_FORMAT_B8G8R8A8_UNORM, np.uint8)
    shrinker.submit(upload(lib, device, page, hdr.DXGI_FORMAT_B8G8R8A8_UNORM))
    check(gpu.same_picture(page, shrinker.read()) is True, "a page full of text is not taken for an error")

    h, w = 1080, 1920
    light = np.dstack([hdr_linear(picture(h, w)) * 2.5, np.ones((h, w), np.float32)]).astype(np.float16)
    light[100:140, 200:260, :3] = 12.0      # an HDR highlight
    shrinker = gpu.MipShrinker(lib.d3d11, lib.dxgi, device, context, w, h, hdr.DXGI_FORMAT_R16G16B16A16_FLOAT, np.float16)
    shrinker.submit(upload(lib, device, light, hdr.DXGI_FORMAT_R16G16B16A16_FLOAT))
    small = shrinker.read()
    check(gpu.same_picture(light, small) is True, "HDR (float16) too")
    conv = hdr.HdrConverter(200.0)
    a = gpu._coarse(np.array(conv.convert(light)))
    b = gpu._coarse(np.array(conv.convert(small, stride=1)))
    check(np.abs(a - b).mean() < 3, f"HDR: same colors after converting (mean difference {np.abs(a - b).mean():.2f} / 255)")


def hdr_linear(rgb):
    x = rgb.astype(np.float32) / 255.0
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


class _WholeCopy:
    """What the capture does without shrinking: copy the whole picture to RAM."""

    def __init__(self, lib, device, context, w, h, dxgi_format, dtype):
        cap = self.cap = capture.DxgiCapture()
        desc = lib.d3d11.D3D11_TEXTURE2D_DESC()
        desc.Width, desc.Height, desc.MipLevels, desc.ArraySize, desc.SampleDesc.Count = w, h, 1, 1, 1
        desc.Format, desc.Usage = dxgi_format, lib.d3d11.D3D11_USAGE_STAGING
        desc.CPUAccessFlags = lib.d3d11.D3D11_CPU_ACCESS_READ
        self.staging = ctypes.POINTER(lib.d3d11.ID3D11Texture2D)()
        device.CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(self.staging))
        self.context = context
        cap._lib, cap._surface = lib, self.staging.QueryInterface(lib.dxgi.IDXGISurface)
        cap._buf, cap.hdr = np.empty((h, w, 4), dtype), False
        cap._bpp = 4 * cap._buf.itemsize

    def submit(self, texture):
        self.context.CopyResource(self.staging, texture)

    def read(self):
        self.cap._read_staging()
        return self.cap._buf


def test_card():
    """The real graphics card, with pictures of our own: works with the monitor off too."""
    print("this PC's graphics card:")
    lib = capture._load_dxgi()
    device, context = open_device(lib, CARD)
    for name, w, h, is_hdr in (("1080p", 1920, 1080, False), ("4K", 3840, 2160, False), ("4K HDR", 3840, 2160, True)):
        rgb = picture(h, w)
        if is_hdr:
            frame = np.dstack([hdr_linear(rgb) * 2.5, np.ones((h, w), np.float32)]).astype(np.float16)
            fmt = hdr.DXGI_FORMAT_R16G16B16A16_FLOAT
        else:
            frame = np.dstack([rgb[..., ::-1], np.full((h, w), 255, np.uint8)])
            fmt = hdr.DXGI_FORMAT_B8G8R8A8_UNORM
        texture = upload(lib, device, frame, fmt)
        conv = hdr.HdrConverter(200.0)
        out = {}
        for kind, worker, stride in (
                ("whole", _WholeCopy(lib, device, context, w, h, fmt, frame.dtype), None),
                ("small", gpu.MipShrinker(lib.d3d11, lib.dxgi, device, context, w, h, fmt, frame.dtype), 1)):
            wall, end = [], time.perf_counter() + 3
            c0 = time.thread_time()
            while time.perf_counter() < end:
                t0 = time.perf_counter()
                worker.submit(texture)
                img = worker.read()
                if is_hdr:
                    img = conv.convert(img, stride=stride)
                wall.append((time.perf_counter() - t0) * 1000)
            out[kind] = np.array(img), np.median(wall), (time.thread_time() - c0) * 1000 / len(wall)
        (a, ms0, cpu0), (b, ms1, cpu1) = out["whole"], out["small"]
        diff = np.abs(gpu._coarse(a) - gpu._coarse(b))
        check(diff.mean() < 3, f"{name}: same colors (mean difference {diff.mean():.2f} / 255)")
        print(f"       {name}: {ms0:.2f} -> {ms1:.2f} ms per frame; processor {cpu0:.2f} -> {cpu1:.2f} ms; "
              f"{frame.nbytes / 1e6:.0f} -> {frame.nbytes / 1e6 / (h * w) * b.shape[0] * b.shape[1]:.1f} MB")


def test_live():
    print("live desktop:")
    os.environ["QT_QPA_PLATFORM"] = "windows"
    from PyQt6.QtGui import QColor, QImage, QPainter
    from PyQt6.QtWidgets import QApplication, QWidget

    app = QApplication.instance() or QApplication(sys.argv)
    rgb = picture(540, 960)

    class Window(QWidget):
        tick = 0

        def paintEvent(self, _event):
            p = QPainter(self)
            p.drawImage(self.rect(), QImage(rgb.tobytes(), 960, 540, 960 * 3, QImage.Format.Format_RGB888))
            p.fillRect(0, 0, 8, 8, QColor(0, 0, Window.tick % 2 * 40))

    win = Window()
    win.setGeometry(200, 150, 960, 540)
    win.show()

    def measure(seconds, kw):
        cap = capture.DxgiCapture(**kw)
        wall, last, frames = [], None, 0
        try:
            cap.open(0)
            cap.grab(0)
            end = time.perf_counter() + seconds
            c0 = time.thread_time()
            while time.perf_counter() < end:
                t0 = time.perf_counter()
                img = cap.grab(50)
                if img is not None:
                    wall.append((time.perf_counter() - t0 - cap.last_wait_s) * 1000)
                    last, frames = img, frames + 1
            cpu = (time.thread_time() - c0) * 1000 / max(frames, 1)
            return np.array(last), cap.scale, np.median(wall), cpu, frames
        finally:
            cap.close()

    def run(seconds=6.0, **kw):
        """(last frame, scale, ms per frame of wall time, ms of CPU, frames). The capture has its own
        thread, as in the app; here the window keeps changing (a still screen delivers no frames)."""
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(measure, seconds, kw)
            while not job.done():
                Window.tick += 1
                win.update()
                app.processEvents()
                time.sleep(0.005)
            return job.result()

    for name, kw in (("normal", {}), ("HDR path", {"force_hdr": True})):
        whole, scale0, ms0, cpu0, n0 = run(shrink=False, **kw)
        small, scale1, ms1, cpu1, n1 = run(shrink=True, **kw)
        check(scale0 == 1 and scale1 > 1, f"{name}: shrunk {scale1} times on the card ({whole.shape} -> {small.shape})")
        diff = np.abs(gpu._coarse(whole) - gpu._coarse(small))
        check(diff.mean() < 3, f"{name}: same colors (mean difference {diff.mean():.2f} / 255)")
        print(f"       {name}: {ms0:.2f} -> {ms1:.2f} ms per frame; processor {cpu0:.2f} -> {cpu1:.2f} ms "
              f"({n0} and {n1} frames)")


def main():
    test_sizes()
    test_lights()
    test_app()
    test_errors()
    test_shrink()
    if "--live" in sys.argv:
        test_card()
        try:
            test_live()
        except capture.DxgiNoFrame:
            check(False, "the desktop delivers no pictures: is the monitor on?")
    print("\nAll capture checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
