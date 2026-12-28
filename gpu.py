"""
Shrink the captured desktop on the graphics card.

The colors only need a few thousand averaged cells, so copying the whole picture to
RAM (8 MB per 1080p frame, 66 MB in 4K HDR) is a waste, most of all while gaming.
Direct3D halves the picture several times by itself (mipmaps: every pixel is the
average of the 2 x 2 under it) and only the small result is copied.
"""

from __future__ import annotations

import ctypes
import math

import comtypes
import numpy as np

import color

MIN_LONG_SIDE = 240     # never smaller than this
MAX_LEVEL = 4

_BIND_SHADER_RESOURCE, _BIND_RENDER_TARGET = 0x8, 0x20
_MISC_GENERATE_MIPS = 0x1
_MAP_READ = 1

# Methods bettercam declares without their arguments, by position in the COM interface
_CREATE_SRV = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
    7, "CreateShaderResourceView")
_GENERATE_MIPS = ctypes.WINFUNCTYPE(None, ctypes.c_void_p)(54, "GenerateMips")


def shrink_level(width: int, height: int) -> int:
    """How many times to halve a picture of this size (0 = leave it alone): the most that still
    gives the lights cells about as big as those of the whole picture."""
    cell = color.reduction_factor(height, width) ** 2
    best, best_error = 0, 0.75
    for level in range(1, MAX_LEVEL + 1):
        h, w, scale = height >> level, width >> level, 1 << level
        if max(h, w) < MIN_LONG_SIDE:
            break
        f = color.reduction_factor(h, w, color.factor_for_scaled(h, w, scale))
        error = abs(math.log2(f * f * scale / cell))
        if error <= best_error:
            best, best_error = level, error
    return best


class MipShrinker:
    """Shrinks textures of one size and format: ``submit(texture)`` on the card, then ``read()``."""

    def __init__(self, d3d11, dxgi, device, context, width, height, dxgi_format, dtype):
        self.level = shrink_level(width, height)
        if self.level == 0:
            raise ValueError(f"{width}x{height} is already small")
        self.scale = 1 << self.level
        self._context = context
        self._mapped = dxgi.DXGI_MAPPED_RECT

        def texture(w, h, levels, usage, bind, cpu, misc):
            desc = d3d11.D3D11_TEXTURE2D_DESC()
            desc.Width, desc.Height, desc.MipLevels, desc.ArraySize = w, h, levels, 1
            desc.Format, desc.Usage = dxgi_format, usage
            desc.SampleDesc.Count, desc.SampleDesc.Quality = 1, 0
            desc.BindFlags, desc.CPUAccessFlags, desc.MiscFlags = bind, cpu, misc
            out = ctypes.POINTER(d3d11.ID3D11Texture2D)()
            device.CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(out))
            return out

        self._chain = texture(width, height, self.level + 1, d3d11.D3D11_USAGE_DEFAULT,
                              _BIND_SHADER_RESOURCE | _BIND_RENDER_TARGET, 0, _MISC_GENERATE_MIPS)
        self._view = ctypes.POINTER(comtypes.IUnknown)()
        _CREATE_SRV(device, self._chain, None, ctypes.byref(self._view))
        w, h = max(1, width >> self.level), max(1, height >> self.level)
        self._staging = texture(w, h, 1, d3d11.D3D11_USAGE_STAGING, 0, d3d11.D3D11_CPU_ACCESS_READ, 0)
        self._surface = self._staging.QueryInterface(dxgi.IDXGISurface)
        self._buf = np.empty((h, w, 4), dtype=dtype)

    def submit(self, texture):
        """Queue the work on the card (returns at once)."""
        ctx = self._context
        ctx.CopySubresourceRegion(self._chain, 0, 0, 0, 0, texture, 0, None)
        _GENERATE_MIPS(ctx, self._view)
        ctx.CopySubresourceRegion(self._staging, 0, 0, 0, 0, self._chain, self.level, None)

    def read(self) -> np.ndarray:
        """The small picture (h, w, 4), once the card is done; a buffer reused by the next one."""
        rect = self._mapped()
        self._surface.Map(ctypes.byref(rect), _MAP_READ)
        try:
            h, w = self._buf.shape[:2]
            row, pitch = w * 4 * self._buf.itemsize, int(rect.Pitch)
            raw = (ctypes.c_uint8 * (pitch * h)).from_address(ctypes.cast(rect.pBits, ctypes.c_void_p).value)
            src = np.frombuffer(raw, dtype=np.uint8).reshape(h, pitch)[:, :row]
            np.copyto(self._buf.view(np.uint8).reshape(h, row), src)
        finally:
            self._surface.Unmap()
        return self._buf


def _coarse(img, rows=9, cols=16):
    """Mean of each of rows x cols blocks of a picture (H, W, >=3), as float."""
    a = np.nan_to_num(img[..., :3].astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    r = np.linspace(0, a.shape[0], rows + 1).astype(int)[:-1]
    c = np.linspace(0, a.shape[1], cols + 1).astype(int)[:-1]
    sums = np.add.reduceat(np.add.reduceat(a, r, axis=0), c, axis=1)
    counts = np.diff(np.append(r, a.shape[0]))[:, None] * np.diff(np.append(c, a.shape[1]))[None, :]
    return sums / counts[..., None]


def same_picture(full, small) -> bool | None:
    """Whether the card shrank ``full`` into ``small`` properly; None if the picture is too dark to
    tell. Guards against drivers that accept the calls and return garbage."""
    white = 255.0 if full.dtype == np.uint8 else 1.0
    # A few pixels tell a black screen, which may last: only then compare every one (once)
    if _coarse(full[::16, ::16]).max() < 0.1 * white:
        return None
    a, b = _coarse(full), _coarse(small)
    diff = np.abs(a - b)
    return bool(np.mean(diff <= 0.05 * white + 0.1 * np.abs(a)) > 0.95)
