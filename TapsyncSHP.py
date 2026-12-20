"""
TapsyncSHP
Screen-reactive lighting for Tapo smart bulbs & light strips on Windows.

Your Tapo lights follow the picture on your monitor in real time (and the
music, or Christmas scenes). Set your devices once and TapsyncSHP runs from
the tray.

Based on TapoSync by Plazor26 (GPL-3.0); see README.md.

Modules:
- settings.py   paths, logging, tapo_devices.json and .env
- engine.py     capture loop + device senders (AmbilightController), no widgets
- zones.py      zone-mapping dialog
- gui.py        main window, dialogs, tray icon
- color.py, capture.py, hdr.py, letterbox.py, audio.py, music.py, xmas.py, discovery.py
"""

from gui import main

if __name__ == "__main__":
    main()
