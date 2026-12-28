# -*- mode: python ; coding: utf-8 -*-
"""
TapsyncSHP PyInstaller spec file.

Build with:
    pyinstaller --clean --noconfirm TapsyncSHP.spec

Output:
    dist/TapsyncSHP/TapsyncSHP.exe  (+ dist/TapsyncSHP/_internal/)
"""

import os
import shutil

from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

# UPX is optional: only compress if it is on the PATH (avoids build warnings otherwise).
use_upx = shutil.which('upx') is not None

a = Analysis(
    ['TapsyncSHP.py'],
    pathex=[SPECPATH],
    binaries=[],
    datas=[
        ('assets/icon.ico', 'assets'),
    ],
    hiddenimports=[
        # Local modules (imported statically; listed so a refactor to lazy imports can't drop them)
        'audio',
        'capture',
        'color',
        'engine',
        'gpu',
        'gui',
        'instance',
        'lights',
        'settings',
        'zones',
        'discovery',
        'hdr',
        'music',
        'xmas',
        'letterbox',
        'mss',
        'mss.windows',
        'numpy',
        'dotenv',
        # tapo is a native extension with Python sub-packages (requests/responses)
        *collect_submodules('tapo'),
        # DXGI capture (capture.py imports these lazily via importlib)
        'bettercam',
        'bettercam.core',
        'bettercam.util.io',
        'bettercam._libs.dxgi',
        'bettercam._libs.d3d11',
        'bettercam._libs.user32',
        'bettercam.processor.numpy_processor',
        'comtypes',
        'comtypes.gen',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter',
        'matplotlib',
        'scipy',
        'pandas',
        'pytest',
        # bettercam only needs these for its optional color conversion / GPU paths, unused here
        'cv2',
        'cupy',
    ],
    noarchive=False,
    cipher=block_cipher,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TapsyncSHP',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=use_upx,
    console=False,
    icon='assets/icon.ico',
    version=os.path.join(SPECPATH, 'version_info.txt'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=use_upx,
    upx_exclude=[],
    name='TapsyncSHP',
)
