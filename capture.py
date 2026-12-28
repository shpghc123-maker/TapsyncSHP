"""
Interchangeable screen capture backends for TapsyncSHP.

- ``DxgiCapture``: DXGI Desktop Duplication (GPU copy; works with exclusive
  fullscreen games, only delivers a frame when the desktop changed).
- ``MssCapture``: GDI ``BitBlt`` through ``mss`` (compatible fallback).

Both return an RGB ``uint8`` array shaped (H, W, 3); it may be a strided view
over a buffer that the backend reuses, so it is only valid until the next
``grab()``/``close()``. Every method must be called from the same thread.

The DXGI backend uses the low-level helpers of ``bettercam`` (or ``dxcam``):
adapter/output enumeration, the D3D11 device and the COM interface
definitions. Frame acquisition and the staging copy are done here because
the high-level ``BetterCam.grab()`` needs OpenCV for RGB output, returns a
view into already-unmapped memory for BGRA output, enumerates outputs only
once at import time and can spin forever when the duplication is lost.
"""

from __future__ import annotations

import ctypes
import importlib
import importlib.util
import logging
import threading
import time
from types import SimpleNamespace
from typing import Protocol

import mss
import numpy as np

import gpu
import hdr

_MSS = getattr(mss, "MSS", mss.mss)  # mss >= 10 deprecates mss.mss

log = logging.getLogger("tapsyncshp.capture")

CAPTURE_AUTO = "auto"
CAPTURE_DXGI = "dxgi"
CAPTURE_GDI = "gdi"
CAPTURE_MODES = (CAPTURE_AUTO, CAPTURE_DXGI, CAPTURE_GDI)
DEFAULT_CAPTURE = CAPTURE_AUTO

DXGI_FIRST_FRAME_TIMEOUT = 2.0  # s without any frame after opening -> fall back to GDI
_DXGI_PACKAGES = ("bettercam", "dxcam")
_DXGI_MAP_READ = 1


def normalize_capture(value) -> str:
    """Config value -> one of CAPTURE_MODES (unknown values become the default)."""
    value = str(value or "").strip().lower()
    return value if value in CAPTURE_MODES else DEFAULT_CAPTURE


class ScreenCapture(Protocol):
    name: str

    def open(self, monitor_index: int) -> None: ...
    # (H, W, 3) RGB uint8; None if no new frame within timeout_ms (GDI never waits)
    def grab(self, timeout_ms: int = 0) -> np.ndarray | None: ...
    def size(self) -> tuple[int, int]: ...     # (w, h)
    def close(self) -> None: ...


class CaptureError(RuntimeError):
    """Capture could not be opened or was lost (resolution change, monitor gone, ...)."""


class DxgiNoFrame(CaptureError):
    """DXGI opened but produced no image in time (e.g. static screen); worth retrying later."""


def _mss_monitor(monitors, monitor_index):
    """TapsyncSHP monitor index (order of mss.monitors[1:]) -> mss monitor dict, primary as fallback."""
    phys_index = monitor_index + 1
    if 1 <= phys_index < len(monitors):
        return monitors[phys_index]
    return monitors[1]


# -----------------------------
# GDI (mss)
# -----------------------------

class MssCapture:
    name = CAPTURE_GDI

    def __init__(self):
        self._sct = None
        self._monitor = None
        self.fallback_reason = None  # why DXGI was not used (set by create_capture)
        self.retry_dxgi = False      # DXGI failure looked transient (set by create_capture)

    def open(self, monitor_index: int) -> None:
        # mss handles are thread-local: open() must run on the capture thread
        self._sct = _MSS()
        # monitors[0] is virtual (all combined), [1..n] are physical displays
        self._monitor = _mss_monitor(self._sct.monitors, monitor_index)

    def grab(self, timeout_ms: int = 0) -> np.ndarray:
        frame = self._sct.grab(self._monitor)
        # frame.raw is zero-copy (frame.bgra is bytes(raw): a full-frame copy)
        bgra = np.frombuffer(frame.raw, dtype=np.uint8).reshape(frame.height, frame.width, 4)
        return bgra[..., :3][:, :, ::-1]

    def size(self) -> tuple[int, int]:
        return int(self._monitor["width"]), int(self._monitor["height"])

    def close(self) -> None:
        sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception as e:
                log.debug("mss close failed: %s", e)


# -----------------------------
# DXGI Desktop Duplication
# -----------------------------

_dxgi_lock = threading.Lock()
_dxgi_lib = None
_dxgi_error = None


def _load_dxgi():
    """Import bettercam (or dxcam) once; returns a namespace with the pieces we use, or None."""
    global _dxgi_lib, _dxgi_error
    with _dxgi_lock:
        if _dxgi_lib is not None or _dxgi_error is not None:
            return _dxgi_lib
        errors = []
        for pkg in _DXGI_PACKAGES:
            try:
                # Importing the package also enumerates the GPUs; on machines without
                # DXGI (some VMs / RDP) that can fail with errors other than ImportError.
                importlib.import_module(pkg)
                core = importlib.import_module(f"{pkg}.core")
                io = importlib.import_module(f"{pkg}.util.io")
                dxgi = importlib.import_module(f"{pkg}._libs.dxgi")
                d3d11 = importlib.import_module(f"{pkg}._libs.d3d11")
                import comtypes
            except Exception as e:
                errors.append(f"{pkg}: {e}")
                continue
            _dxgi_lib = SimpleNamespace(
                package=pkg, Device=core.Device, Output=core.Output,
                enum_adapters=io.enum_dxgi_adapters, enum_outputs=io.enum_dxgi_outputs,
                dxgi=dxgi, d3d11=d3d11, COMError=comtypes.COMError,
            )
            return _dxgi_lib
        _dxgi_error = "; ".join(errors) or "no DXGI capture library"
        return None


def dxgi_installed() -> bool:
    """Cheap check (no import, no GPU enumeration) that a DXGI library is installed."""
    if _dxgi_lib is not None:
        return True
    for pkg in _DXGI_PACKAGES:
        try:
            if importlib.util.find_spec(pkg) is not None:
                return True
        except (ImportError, ValueError):
            pass
    return False


def dxgi_available() -> bool:
    """True if a DXGI capture library (bettercam/dxcam) imports and initializes."""
    return _load_dxgi() is not None


def dxgi_unavailable_reason() -> str | None:
    _load_dxgi()
    return _dxgi_error


def _hresult(err) -> int:
    return ctypes.c_uint32(err.args[0]).value if err.args else 0


class DxgiCapture:
    name = CAPTURE_DXGI

    def __init__(self, first_frame_timeout: float = DXGI_FIRST_FRAME_TIMEOUT, force_hdr: bool = False,
                 shrink: bool = True):
        self.first_frame_timeout = first_frame_timeout
        self.force_hdr = force_hdr  # tests: take the HDR (float16) path on an SDR desktop too
        self.shrink = shrink        # shrink the picture on the graphics card (see gpu.py)
        self.scale = 1              # how many times smaller than the screen the frames are
        self._shrinker = None
        self._trusted = False       # its result was compared with the whole picture and is right
        self.hdr = False            # desktop duplicated as float16 scRGB and converted (see hdr.py)
        self._hdr_conv = None
        self._bpp = 4               # bytes per pixel of the duplicated surface
        self.fallback_reason = None
        self._lib = None
        self._device = None
        self._context = None
        self._output = None
        self._dup = None
        self._staging = None
        self._surface = None
        self._buf = None      # (sh, sw, 4) BGRA, unrotated surface layout
        self._view = None     # RGB view of _buf in desktop orientation
        self._size = (0, 0)
        self._pending = False  # first frame acquired by open(), not yet returned
        self.output_info = ""
        self.last_wait_s = 0.0  # time the last grab() spent waiting for a new frame

    def open(self, monitor_index: int) -> None:
        lib = _load_dxgi()
        if lib is None:
            raise CaptureError(f"DXGI not available ({_dxgi_error})")
        self._lib = lib
        try:
            self._open(lib, monitor_index)
        except Exception:
            self.close()
            raise

    def _open(self, lib, monitor_index):
        self._trusted, self.scale = False, 1
        with _MSS() as sct:
            mon = _mss_monitor(sct.monitors, monitor_index)
        target = (int(mon["left"]), int(mon["top"]), int(mon["width"]), int(mon["height"]))

        # Same display as mss: match by desktop position + size (mss order != DXGI order)
        found = None
        for adapter in lib.enum_adapters():
            for p_output in lib.enum_outputs(adapter):
                output = lib.Output(p_output)
                rc = output.desc.DesktopCoordinates
                rect = (rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top)
                if output.attached_to_desktop and rect == target:
                    found = (adapter, output)
                    break
            if found:
                break
        if found is None:
            raise CaptureError(f"no DXGI output matches display {monitor_index + 1} {target}")
        adapter, output = found

        d3d11, dxgi = lib.d3d11, lib.dxgi
        device = lib.Device(adapter)
        self._device = device.device
        self._context = device.im_context
        self._output = output
        self.output_info = f"{device.description.strip()} {output.devicename}"

        # HDR desktop: duplicate it as float16 scRGB (the 8-bit copy Windows makes is washed out)
        out6, desc1 = hdr.output_desc1(dxgi, output.output)
        want_hdr = out6 is not None and (hdr.is_hdr(desc1) or self.force_hdr)

        sw, sh = output.surface_size  # unrotated texture size
        dup = None
        if want_hdr:
            try:
                formats = (ctypes.c_uint * 1)(hdr.DXGI_FORMAT_R16G16B16A16_FLOAT)
                dup = ctypes.POINTER(dxgi.IDXGIOutputDuplication)()
                out6.DuplicateOutput1(self._device, 0, 1, formats, ctypes.byref(dup))
                white = hdr.sdr_white_nits(output.devicename)
                self._hdr_conv = hdr.HdrConverter(white)
                self.hdr, self._bpp = True, 8
                self.output_info += f" HDR (SDR white {self._hdr_conv.sdr_white:.0f} nits)"
                log.info("HDR desktop: capturing float16 scRGB, SDR white %.0f nits%s",
                         self._hdr_conv.sdr_white, "" if white else " (default)")
            except Exception as e:
                log.warning("HDR capture not available (%s); colors may look washed out", e)
                dup = None

        desc = d3d11.D3D11_TEXTURE2D_DESC()
        desc.Width, desc.Height = sw, sh
        desc.Format = hdr.DXGI_FORMAT_R16G16B16A16_FLOAT if self.hdr else d3d11.DXGI_FORMAT_B8G8R8A8_UNORM
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.SampleDesc.Count = 1
        desc.SampleDesc.Quality = 0
        desc.Usage = d3d11.D3D11_USAGE_STAGING
        desc.CPUAccessFlags = d3d11.D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0
        desc.BindFlags = 0
        staging = ctypes.POINTER(d3d11.ID3D11Texture2D)()
        self._device.CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(staging))
        self._staging = staging
        self._surface = staging.QueryInterface(dxgi.IDXGISurface)

        if dup is None:
            dup = ctypes.POINTER(dxgi.IDXGIOutputDuplication)()
            output.output.DuplicateOutput(self._device, ctypes.byref(dup))
        self._dup = dup

        self._rotation = output.rotation_angle
        if self.hdr:
            self._buf = np.empty((sh, sw, 4), dtype=np.float16)   # RGBA scRGB
            view = self._rotate(np.empty(hdr.HdrConverter.output_shape(sh, sw) + (3,), dtype=np.uint8))
        else:
            self._buf = np.empty((sh, sw, 4), dtype=np.uint8)
            view = self._rotate(self._buf[..., 2::-1])  # BGRA -> RGB, zero-copy
        self._view = view
        self._size = (int(view.shape[1]), int(view.shape[0]))

        if self.shrink:
            try:
                fmt = hdr.DXGI_FORMAT_R16G16B16A16_FLOAT if self.hdr else d3d11.DXGI_FORMAT_B8G8R8A8_UNORM
                if gpu.shrink_level(sw, sh):
                    self._shrinker = gpu.MipShrinker(d3d11, dxgi, self._device, self._context, sw, sh, fmt,
                                                     self._buf.dtype)
            except Exception as e:
                log.info("The picture cannot be shrunk on the graphics card (%s): copying it whole", e)

        # The first acquisition can be pointer-only with an empty texture: wait for a
        # presented image. None within the timeout -> not usable now (or a static screen).
        deadline = time.perf_counter() + self.first_frame_timeout
        while not self._acquire(100):
            if time.perf_counter() >= deadline:
                raise DxgiNoFrame(f"DXGI delivered no frame in {self.first_frame_timeout:.0f} s")
        self._pending = True

    def _rotate(self, view):
        if self._rotation == 90:
            return np.rot90(view, axes=(1, 0))
        if self._rotation == 180:
            return np.rot90(view, k=2, axes=(0, 1))
        if self._rotation == 270:
            return np.rot90(view, axes=(0, 1))
        return view

    def _acquire(self, timeout_ms):
        """Copy a new desktop frame into _buf. False if the image did not change."""
        dxgi = self._lib.dxgi
        info = dxgi.DXGI_OUTDUPL_FRAME_INFO()
        res = ctypes.POINTER(dxgi.IDXGIResource)()
        t0 = time.perf_counter()
        try:
            # ctypes releases the GIL during the wait
            self._dup.AcquireNextFrame(timeout_ms, ctypes.byref(info), ctypes.byref(res))
            self.last_wait_s = time.perf_counter() - t0
        except self._lib.COMError as e:
            hr = _hresult(e)
            if hr == dxgi.DXGI_ERROR_WAIT_TIMEOUT:
                return False
            if hr == dxgi.DXGI_ERROR_ACCESS_LOST:
                raise CaptureError("DXGI access lost (mode change, secure desktop or fullscreen switch)") from e
            raise
        try:
            # LastPresentTime == 0: only the mouse pointer changed
            if info.LastPresentTime == 0:
                return False
            texture = res.QueryInterface(self._lib.d3d11.ID3D11Texture2D)
            if not self._trusted:
                self._context.CopyResource(self._staging, texture)
            if self._shrinker is not None:
                self._on_card(self._shrinker.submit, texture)
            del texture
        finally:
            del res
            self._dup.ReleaseFrame()
        if not self._trusted:
            self._read_staging()
        if self._shrinker is not None:
            self._read_small()
        return True

    def _on_card(self, work, *args):
        """Run one step of the shrinking. Until it has worked once, an error only means that this
        card cannot do it (None: whole pictures are copied); later it is a capture error."""
        try:
            return work(*args)
        except Exception as e:
            if self._trusted:
                raise
            log.warning("The graphics card cannot shrink the picture (%s): copying it whole", e)
            self._shrinker = None
            return None

    def _read_small(self):
        """Use the picture shrunk by the card, once it has proved to be the same as the whole one."""
        small = self._on_card(self._shrinker.read)
        if small is None:
            return
        if not self._trusted:
            same = gpu.same_picture(self._buf, small)
            if same is None:
                return      # black screen: undecided, the whole picture is used meanwhile
            if not same:
                log.warning("The graphics card does not shrink the picture properly: copying it whole")
                self._shrinker = None
                return
            self._trusted = True
            self._staging = self._surface = None    # not needed any more
            self._buf = None
            self.scale = self._shrinker.scale
            log.info("The graphics card shrinks the picture %d times", self.scale)
        self._view = self._rotate(self._hdr_conv.convert(small, stride=1) if self.hdr else small[..., 2::-1])

    def _read_staging(self):
        rect = self._lib.dxgi.DXGI_MAPPED_RECT()
        self._surface.Map(ctypes.byref(rect), _DXGI_MAP_READ)  # waits for CopyResource
        try:
            sh, sw = self._buf.shape[:2]
            pitch = int(rect.Pitch)
            addr = ctypes.cast(rect.pBits, ctypes.c_void_p).value
            raw = (ctypes.c_uint8 * (pitch * sh)).from_address(addr)
            src = np.frombuffer(raw, dtype=np.uint8).reshape(sh, pitch)[:, : sw * self._bpp]
            np.copyto(self._buf.view(np.uint8).reshape(sh, sw * self._bpp), src)
        finally:
            self._surface.Unmap()
        if self.hdr:
            self._view = self._rotate(self._hdr_conv.convert(self._buf))

    def grab(self, timeout_ms: int = 0) -> np.ndarray | None:
        if self._dup is None:
            raise CaptureError("DXGI capture is closed")
        self.last_wait_s = 0.0
        if self._pending:
            self._pending = False
            return self._view
        return self._view if self._acquire(timeout_ms) else None

    def size(self) -> tuple[int, int]:
        return self._size

    def close(self) -> None:
        # comtypes pointers Release() themselves when collected; calling Release()
        # explicitly as well (like bettercam's release()) would free them twice.
        self._pending = False
        self._view = None
        self._buf = None
        self._dup = None
        self._surface = None
        self._staging = None
        self._shrinker = None
        self._output = None
        self._context = None
        self._device = None


# -----------------------------
# Factory
# -----------------------------

def create_capture(preferred: str, monitor_index: int) -> ScreenCapture:
    """Open the preferred backend; "auto"/"dxgi" fall back to GDI when DXGI fails.

    A fallback MssCapture carries the reason in ``fallback_reason`` and sets
    ``retry_dxgi`` when the DXGI failure looked transient.
    """
    preferred = normalize_capture(preferred)
    reason = None
    retry = False
    if preferred != CAPTURE_GDI:
        if not dxgi_available():
            reason = f"DXGI library not available ({_dxgi_error})"
        else:
            cap = DxgiCapture()
            try:
                cap.open(monitor_index)
                return cap
            except Exception as e:
                cap.close()
                reason = str(e) or type(e).__name__
                retry = isinstance(e, DxgiNoFrame)
    cap = MssCapture()
    cap.open(monitor_index)
    cap.fallback_reason = reason
    cap.retry_dxgi = retry
    return cap
