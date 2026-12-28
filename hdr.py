"""
HDR support for the DXGI capture.

With Windows HDR on, the classic desktop duplication hands out an 8-bit image
that Windows squeezes from the HDR desktop, and colors come out washed out.
Here the desktop is duplicated in its native 16-bit float format (scRGB:
linear light, BT.709 primaries, 1.0 = 80 nits) and converted to the sRGB
picture the color pipeline expects:

* light is scaled so Windows' "SDR content brightness" white becomes 1.0,
  so SDR windows and HDR video both look as they do on screen;
* highlights above that white are compressed softly, by the brightest
  channel, so a bright orange stays orange instead of clipping to yellow;
* out-of-gamut (negative) values are dropped and sRGB gamma applied.

All of it is a few table lookups over a frame sampled down to ~640 px wide (the
color pipeline reduces it to at most 160 x 100 cells anyway), ~8 ms per frame.
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes

import numpy as np

log = logging.getLogger("tapsyncshp.capture")

DXGI_FORMAT_R16G16B16A16_FLOAT = 10
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020 = 12   # the desktop color space when HDR is on

SCRGB_NITS = 80.0              # scRGB 1.0
DEFAULT_SDR_WHITE_NITS = 200.0  # used if Windows does not report its SDR white level
KNEE = 0.9                      # brightness (x SDR white) where highlight compression starts
ENC_STEPS = 4096                # resolution of the linear -> sRGB table
TARGET_WIDTH = 640              # converted frame width (sampling stride = width // this, at least 2)
PEAK_MAX = 64.0                 # brightest level (x SDR white) the highlight table covers
PEAK_STEPS = 4096


# -----------------------------
# COM interfaces (IDXGIOutput2..6, appended to bettercam's IDXGIOutput1 vtable)
# -----------------------------

class DXGI_OUTPUT_DESC1(ctypes.Structure):
    _fields_ = [
        ("DeviceName", wintypes.WCHAR * 32),
        ("DesktopCoordinates", wintypes.RECT),
        ("AttachedToDesktop", wintypes.BOOL),
        ("Rotation", ctypes.c_uint),
        ("Monitor", wintypes.HMONITOR),
        ("BitsPerColor", ctypes.c_uint),
        ("ColorSpace", ctypes.c_uint),
        ("RedPrimary", ctypes.c_float * 2),
        ("GreenPrimary", ctypes.c_float * 2),
        ("BluePrimary", ctypes.c_float * 2),
        ("WhitePoint", ctypes.c_float * 2),
        ("MinLuminance", ctypes.c_float),
        ("MaxLuminance", ctypes.c_float),
        ("MaxFullFrameLuminance", ctypes.c_float),
    ]


_interfaces = {}


def output6_interface(dxgi):
    """IDXGIOutput6 built on the IDXGIOutput1 definition of the loaded DXGI library."""
    key = id(dxgi)
    if key in _interfaces:
        return _interfaces[key]
    import comtypes
    from comtypes import GUID, HRESULT, STDMETHOD

    class IDXGIOutput2(dxgi.IDXGIOutput1):
        _iid_ = GUID("{595e39d1-2724-4663-99b1-da969de28364}")
        _methods_ = [STDMETHOD(HRESULT, "SupportsOverlays", [])]  # noqa: RUF012 (comtypes idiom)

    class IDXGIOutput3(IDXGIOutput2):
        _iid_ = GUID("{8a6bb301-7e7e-41F4-a8e0-5b32f7f99b18}")
        _methods_ = [STDMETHOD(HRESULT, "CheckOverlaySupport",  # noqa: RUF012 (comtypes idiom)
                               [ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)])]

    class IDXGIOutput4(IDXGIOutput3):
        _iid_ = GUID("{dc7dca35-2196-414d-9F53-617884032a60}")
        _methods_ = [STDMETHOD(HRESULT, "CheckOverlayColorSpaceSupport",  # noqa: RUF012 (comtypes idiom)
                               [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)])]

    class IDXGIOutput5(IDXGIOutput4):
        _iid_ = GUID("{80A07424-AB52-42EB-833C-0C42FD282D98}")
        _methods_ = [STDMETHOD(HRESULT, "DuplicateOutput1",  # noqa: RUF012 (comtypes idiom)
                               [ctypes.POINTER(comtypes.IUnknown), ctypes.c_uint, ctypes.c_uint,
                                ctypes.POINTER(ctypes.c_uint),
                                ctypes.POINTER(ctypes.POINTER(dxgi.IDXGIOutputDuplication))])]

    class IDXGIOutput6(IDXGIOutput5):
        _iid_ = GUID("{068346e8-aaec-4b84-add7-137f513f77a1}")
        _methods_ = [STDMETHOD(HRESULT, "GetDesc1", [ctypes.POINTER(DXGI_OUTPUT_DESC1)]),  # noqa: RUF012 (comtypes idiom)
                     STDMETHOD(HRESULT, "CheckHardwareCompositionSupport", [ctypes.POINTER(ctypes.c_uint)])]

    _interfaces[key] = IDXGIOutput6
    return IDXGIOutput6


def output_desc1(dxgi, p_output):
    """(IDXGIOutput6 pointer, DXGI_OUTPUT_DESC1) of an output, or (None, None) on older Windows."""
    try:
        out6 = p_output.QueryInterface(output6_interface(dxgi))
        desc = DXGI_OUTPUT_DESC1()
        out6.GetDesc1(ctypes.byref(desc))
        return out6, desc
    except Exception as e:
        log.debug("IDXGIOutput6 not available: %s", e)
        return None, None


def is_hdr(desc) -> bool:
    return desc is not None and desc.ColorSpace == DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020


# -----------------------------
# Windows "SDR content brightness" (DisplayConfig)
# -----------------------------

class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _PathSourceInfo(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("statusFlags", ctypes.c_uint32)]


class _PathTargetInfo(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshNum", ctypes.c_uint32), ("refreshDen", ctypes.c_uint32),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", wintypes.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class _PathInfo(ctypes.Structure):
    _fields_ = [("sourceInfo", _PathSourceInfo), ("targetInfo", _PathTargetInfo), ("flags", ctypes.c_uint32)]


class _ModeInfo(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_byte * 64)]


class _Header(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", _LUID), ("id", ctypes.c_uint32)]


class _SourceName(ctypes.Structure):
    _fields_ = [("header", _Header), ("viewGdiDeviceName", wintypes.WCHAR * 32)]


class _SdrWhite(ctypes.Structure):
    _fields_ = [("header", _Header), ("SDRWhiteLevel", ctypes.c_ulong)]


_QDC_ONLY_ACTIVE_PATHS = 2
_GET_SOURCE_NAME = 1
_GET_SDR_WHITE_LEVEL = 11


def sdr_white_nits(gdi_device_name: str) -> float | None:
    """Windows' SDR white level for a display such as r'\\\\.\\DISPLAY1', in nits (None if unknown)."""
    try:
        user32 = ctypes.WinDLL("user32")
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        if user32.GetDisplayConfigBufferSizes(_QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes)):
            return None
        paths = (_PathInfo * n_paths.value)()
        modes = (_ModeInfo * n_modes.value)()
        if user32.QueryDisplayConfig(_QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths,
                                     ctypes.byref(n_modes), modes, None):
            return None
        for path in paths[:n_paths.value]:
            src = _SourceName()
            src.header.type, src.header.size = _GET_SOURCE_NAME, ctypes.sizeof(_SourceName)
            src.header.adapterId, src.header.id = path.sourceInfo.adapterId, path.sourceInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(src)) or src.viewGdiDeviceName != gdi_device_name:
                continue
            white = _SdrWhite()
            white.header.type, white.header.size = _GET_SDR_WHITE_LEVEL, ctypes.sizeof(_SdrWhite)
            white.header.adapterId, white.header.id = path.targetInfo.adapterId, path.targetInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(white)):
                return None
            return white.SDRWhiteLevel / 1000.0 * SCRGB_NITS  # 1000 = 80 nits
    except Exception as e:
        log.debug("SDR white level unavailable: %s", e)
    return None


# -----------------------------
# scRGB (float16) -> sRGB uint8
# -----------------------------

def _srgb_encode(x):
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1.0 / 2.4) - 0.055)


def compress_highlights(m, knee=KNEE):
    """Brightness above `knee` rolled off smoothly towards 1 (same slope at the knee)."""
    m = np.asarray(m, dtype=np.float32)
    head = 1.0 - knee
    over = np.maximum(m - knee, 0.0)
    return np.where(m <= knee, m, knee + head * (1.0 - np.exp(-over / head))).astype(np.float32)


def sample_stride(width: int) -> int:
    return max(2, round(width / TARGET_WIDTH))


class HdrConverter:
    """Converts a float16 scRGB frame (H, W, 4) into a smaller sRGB uint8 frame (see sample_stride)."""

    def __init__(self, sdr_white_nits_value: float | None):
        self.sdr_white = float(sdr_white_nits_value or DEFAULT_SDR_WHITE_NITS)
        scale = SCRGB_NITS / self.sdr_white
        bits = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float32)
        bits = np.nan_to_num(bits, nan=0.0, posinf=0.0, neginf=0.0)
        self._linear = np.maximum(bits, 0.0) * scale            # fp16 bit pattern -> linear, SDR white = 1
        self._encode = np.round(_srgb_encode(np.arange(ENC_STEPS, dtype=np.float32) / (ENC_STEPS - 1)) * 255
                                ).astype(np.uint8)
        # Gain applied to a pixel as a function of its brightest channel (1 below the knee),
        # pre-multiplied by the encode table size
        peaks = np.arange(PEAK_STEPS, dtype=np.float32) * (PEAK_MAX / (PEAK_STEPS - 1))
        gain = compress_highlights(peaks) / np.maximum(peaks, 1e-6)
        gain[peaks <= KNEE] = 1.0
        self._gain = (gain * (ENC_STEPS - 1)).astype(np.float32)
        self._out = None

    @staticmethod
    def output_shape(height: int, width: int) -> tuple[int, int]:
        k = sample_stride(width)
        return -(-height // k), -(-width // k)

    def convert(self, frame: np.ndarray, stride: int | None = None) -> np.ndarray:
        """frame: (H, W, >=3) float16 RGB(A) -> (H/k, W/k, 3) uint8 sRGB (a reused buffer).
        k = ``stride`` (1 for a frame already shrunk), by default sample_stride(W)."""
        k = stride or sample_stride(frame.shape[1])
        bits = np.ascontiguousarray(frame[::k, ::k, :3]).view(np.uint16)
        rgb = self._linear[bits]                                   # (h, w, 3) float32 linear
        # (max over the last axis by hand: ~10x faster than rgb.max(axis=2))
        peak = np.maximum(np.maximum(rgb[..., 0], rgb[..., 1]), rgb[..., 2])
        np.minimum(peak, PEAK_MAX, out=peak)
        peak *= (PEAK_STEPS - 1) / PEAK_MAX
        rgb *= self._gain[peak.astype(np.int32)][..., None]
        np.minimum(rgb, ENC_STEPS - 1, out=rgb)
        out = self._encode[rgb.astype(np.int32)]
        if self._out is None or self._out.shape != out.shape:
            self._out = np.empty_like(out)
        np.copyto(self._out, out)
        return self._out
