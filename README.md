<p align="center">
  <img src="assets/icon.ico" width="96" alt="TapsyncSHP icon">
</p>

<h1 align="center">TapsyncSHP</h1>

<p align="center">
  Real-time screen-reactive ambient lighting for TP-Link Tapo smart bulbs and light strips.
  <br>
  <strong>No cloud. No subscriptions. No extra hardware.</strong>
</p>

<p align="center">
  <a href="../../releases/latest"><img src="https://img.shields.io/github/v/release/shpghc123-maker/TapsyncSHP?style=flat-square&label=download&color=blue" alt="Download"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/shpghc123-maker/TapsyncSHP?style=flat-square&color=green" alt="GPL-3.0"></a>
  <a href="../../actions/workflows/build-release.yml"><img src="https://img.shields.io/github/actions/workflow/status/shpghc123-maker/TapsyncSHP/build-release.yml?style=flat-square&label=build" alt="Build"></a>
  <img src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D4?style=flat-square" alt="Platform">
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python">
</p>

---

TapsyncSHP captures the dominant color from your screen in real time and pushes it to your Tapo smart lights over the local network — turning your room into a reactive, immersive environment for gaming, movies, or everyday use.

It runs entirely offline. Your credentials stay on your machine. Nothing is ever uploaded.

TapsyncSHP is a modified and extended version of [TapoSync](https://github.com/Plazor26/TapoSync) by Plazor26, released under the same GPL-3.0 license.

## Features

- **Real-time color sync** — high-frequency screen sampling with sub-second latency to your lights
- **Multi-device control** — drive multiple Tapo bulbs and light strips simultaneously over async I/O
- **Frosted glass UI** — Windows acrylic blur composited via the undocumented `SetWindowCompositionAttribute` Win32 API
- **System tray integration** — minimize-to-tray with full background operation and tray notifications
- **Finds your lights by itself** — **Buscar** lists the Tapo lights on your network (a local broadcast, no login), and a light is then followed by its MAC address: if the router gives it a new IP, TapsyncSHP finds it again and saves the new address
- **Light on the PC** — the graphics card shrinks each frame and only the small picture is copied (4K HDR: 1 MB per frame instead of 66 MB), so games keep their frames
- **HDR aware** — with Windows HDR on, the desktop is captured in 16-bit (scRGB) and converted with Windows' own SDR white level, so colors are not washed out
- **Strip zones** — map strip segments to the screen borders, center lines or 12 vertical columns (zigzag walls), with named profiles
- **Music and Christmas modes** — a graphic equalizer and beat effects from whatever the PC plays, or Christmas light scenes
- **Smart failure recovery** — each device is retried on its own (session refresh or full reconnect every 2 s) with a non-blocking notice after 20 s without response; only when every device has been unreachable for 20 s does TapsyncSHP stop and warn. Lights that are off when the sync starts join when they come back, and suspending the PC does not stop the sync
- **Starts with Windows, on its own** — syncing from the tray, waiting for the lights if the Wi-Fi is not up yet; opening the app twice just brings the first window back
- **Installer or portable** — per-user installer (no admin rights) or a portable folder
- **Zero telemetry** — no cloud, no analytics, no network calls beyond your local Wi-Fi

## Download

**[Download the latest release](../../releases/latest)**:

- `TapsyncSHP-<version>-Setup.exe` — installer (per user, no admin rights; optional desktop icon and start with Windows). Updates install over the previous version and keep your settings.
- `TapsyncSHP-<version>-portable.zip` — extract anywhere and run `TapsyncSHP.exe`.

No Python needed. Windows may show a SmartScreen warning because the exe is not code-signed: choose *More info → Run anyway*.

## Usage

The interface is in Spanish; its names are used below.

1. Launch `TapsyncSHP.exe`
2. Click **Cuenta Tapo** and enter your TP-Link Tapo email and password
3. Click **Agregar luz**, then **Buscar** next to it, and pick your light (or type its IP and select the model)
4. Click **Guardar e iniciar** (**Detener** stops the sync)
5. Minimize — TapsyncSHP continues from the system tray

**Barras negras (letterbox / pillarbox):** when watching a 2.39:1 movie on a 16:9 screen, the borders must be sampled from the real picture instead of the black bars. The default **Automático** mode (also in the tray menu) detects the bars every 250 ms on the reduced full frame: new bars are applied only after 1.5 s of consistent detections (fades to black and dark scenes don't shrink the picture), while bars disappearing (movie ends, back to the desktop) are applied immediately; subtitles drawn inside the bottom bar are ignored and detected bars snap to the presets below. The status label shows e.g. `Barras negras (auto): 12.8 % ↕ (≈2.39:1)`. You can also pick a fixed preset (`1.85:1`, `2.00:1`, `2.35:1`, `2.39:1 / 2.40:1`, `4:3`), resolved against the captured display's real resolution, or **A medida…** to enter each bar as a % of the screen. Changes apply instantly while running and are saved immediately. The active region always keeps at least 30 % of the screen height and width (auto crops at most 35 % per side). `python tools/test_letterbox.py` checks the detector and the hysteresis on synthetic frames.

**Captura:** the **Captura** selector picks how the screen is read. **DXGI (GPU)** uses Desktop Duplication (via the `bettercam` package): ~2 ms per 1080p frame instead of 15–30 ms, it also captures exclusive-fullscreen games, and it only delivers a frame when the screen changed (a static screen costs nothing; counted as `idle_frames` in `[stats]`). **GDI (compatible)** is the classic `mss` capture. **Automática** (default) uses DXGI and falls back to GDI when it is not available (hybrid-GPU laptops, RDP sessions, `bettercam` not installed), showing "Se usa la captura GDI (DXGI no está disponible)". The backend in use is shown in the status label and as `src=` in `[stats]`. Resolution changes, lock screen or unplugging the display reopen the capture automatically. With DXGI the graphics card halves the picture two or three times (Direct3D mipmaps, `gpu.py`) and only that small picture is copied to RAM. The first frame is compared with a whole copy: if the card does not shrink it properly, whole frames are copied as before. On 4K and 3440x1440 screens the color cells are those of a screen half that size (120x67 at 4K); with HDR on, fine high-contrast detail such as text averages a little brighter than before. `python tools/test_capture.py --live` measures it on your PC.

**Música (ecualizador gráfico):** the third **Modo** follows the music the PC is playing (any app: Spotify, YouTube, VirtualDJ…), captured straight from the default sound output through WASAPI loopback — no microphone, no extra drivers. The sound is analyzed 100 times per second into 16 frequency bands (40 Hz – 16 kHz) with automatic gain, a bass-onset beat detector and a tempo (BPM) tracker. Effects (**Efecto**), modeled on the most used audio-reactive LED designs (WLED sound-reactive and scottlawsonbc/audio-reactive-led-strip): *Ecualizador* (one bar per band, bass in the middle), *Vúmetro con gravedad*, *Energía desde el centro*, *Ondas desde el centro*, *Pulso al ritmo* and *Pantalla al ritmo* (the screen colors pumped by the music). **Paleta**: rainbow, fire, ocean, neon, sunset or the screen's own colors. An L930 takes ~4 updates per second, so beat effects are drawn for the moment the strip will actually change (`music_lead`, a share of the measured send time), using the predicted beat. `python tools/test_music.py` checks the analysis, every effect and the sender with synthetic music.

**Navidad:** the fourth **Modo** turns the lights into Christmas lights, independent of the screen. Pick the scene in **Efecto**: classic tree of big C9 bulbs, warm-white fairy lights, red and white twinkles over holly green, candy cane, red/white/green garland chase, falling snow, fireplace, or a show that cycles through all of them. Every light keeps its own clock and color (as in Mark Kriegsman's TwinkleFOX for FastLED) and warm bulbs turn redder as they dim, like incandescent ones. The screen is not captured in this mode.

**Center lines:** besides the four screen borders, strip segments can be mapped to **Centro H** (a horizontal line through the middle of the picture, `"center"` in the config) or **Centro V** (a vertical one, `"vcenter"`), in **Mapear zonas**.

**12 vertical columns:** for a strip laid out as vertical lines across a wall (down, fold, up, fold, down…), **Mapear zonas** can map segments to **Col 1**–**Col 12** (`"col1"`…`"col12"`, left to right; each samples a full-height band 1/12 of the picture wide). **Zigzag ×12** splits the selected segments, or the whole strip, into 12 equal columns with alternating direction (pick the side where the strip starts — right by default — and whether its first column goes down or up); **⇆ Espejar** swaps the column order of a mapping already made (Col 1 ↔ Col 12…); single columns can be fixed by hand with the column list and **Asignar**.

Since 5.6 the columns have their own, lighter filters: a column holds only 4-5 segments, and the border filters (spatial blend over 2 neighbours, half-width window overlap, spill onto dark neighbours, 0.5 s trails) mixed most of the column into each segment — with a different color in every zone, half of them came out more than 30° off (median 30°). Columns now use no spatial blend, a 0.1 window overlap, no spill and trails of at most 0.25 s: median error ~4°, none above 30°. Borders and center lines give exactly the same colors as before. The column values are `column_blend`, `column_overlap`, `column_spread` and `column_trail_s` under `tuning`.

**Colores: Natural / Vivos:** *Natural* (default) is each zone's average color, as always. *Vivos* gives saturated, bright pixels more weight (their hue and saturation sums count 1 + 8·(s·v)² times), so a small vivid object over a gray or dark background keeps its full color instead of turning pale (on gray: 100 % saturation instead of ~83 %). Acts at once and is saved as `color_weighting` (`"natural"` / `"vivid"`) under `tuning`; not used by the Christmas mode.

**Retener destellos:** an L930 takes ~0.4 s per update, so a flash shorter than that could appear and vanish between two updates and never reach the strip (a 120 ms flash was lost ~3 times out of 4 with a busy strip). With this checkbox (on by default, video mode) TapsyncSHP keeps the last second of computed frames; for each update it looks at the frames shown since the previous one and, segment by segment, sends the most striking one when it beats the current picture by 15 points of brightness or of saturation·brightness and was not sent already. The held segment goes out unsmoothed in that update and is back to the current picture in the next. It never adds updates (a still picture sends exactly as before) and it does not hold back scene cuts: after a cut only the new scene counts, unless the picture came back to how it was (a whole-screen flash). Saved as `hold_flashes` under `tuning`; `python tools/test_zigzag_color.py` checks all of the above with synthetic videos and a fake strip.

**Dark videos and nights:** three sliders under the selectors. **Brillo mínimo** (0-60 %) spreads the brightness of every lit segment over [minimum, 100 %], so dark scenes never get too dim; pure black (bars, fades to black) still turns the strip off. **Realce de oscuros** (0-100) lifts the dark parts of the picture and leaves the bright ones. Both are 0 by default (no change), act at once while running, apply to the two screen modes (video and soft) and are saved as `min_brightness` / `dark_boost` under `tuning`. **Brillo máximo** (10-100 %) caps how bright the lights get, in every mode, by scaling them down (colors and contrast are kept); saved as `max_brightness`.

**Al detener:** *Apagar las luces* (default) or *Dejarlas como estaban*: the state each light had when the sync started (on or off, color, white or effect) is read before the first update and put back at the end. Saved as `on_stop` (`"off"` / `"restore"`).

**Blancos naturales** (on by default): bulbs draw almost-gray colors with their white LEDs (`set_color_temperature`) instead of mixing them from red, green and blue. Only for the L530, L535 and L630; strips are not affected. Saved as `natural_whites`.

**Signal and temperature:** while syncing, the window shows the Wi-Fi signal of each light (asked once a minute) and warns if one reports that it is overheating.

**Start with Windows** (an option of the installer): the app starts hidden in the tray with `--startup` and syncs by itself, waiting for the lights as long as it takes; the window opens only if there is something to set up. Only one copy runs at a time: opening it again shows the one already open.

**Zone profiles:** **Mapear zonas** can keep several named mappings. **Guardar como…** stores the current one, picking it in **Perfil** loads it (a profile made for another strip model is trimmed to this strip's segments) and **Borrar** removes it. They are saved right away under `"zone_profiles"` in `tapo_devices.json`.

**Modo:** *Películas y videos musicales* follows cuts and motion at once; *Imágenes suaves* is for slow pictures: every change (cuts included) melts in slowly and neighbouring segments mix. The soft mode has its own smoothing, so the **Suavizado** selector is disabled there.

**Respuesta (Rápida / Equilibrada / Suave):** an L930 takes one write at a time and each takes ~0.4 s (the physical limit: nothing on the PC makes a write faster). Until 5.6 every small step of a slow scene or fade was sent, so the strip was busy ~100 % of the time and a scene cut had to wait for the write in flight (~150-230 ms on average in the tests, up to a whole write). Since 5.7, in the two screen modes, every possible update is classified:
- *urgent* — a scene cut, abrupt changes in 3 or more zones, a held flash (**Retener destellos**), or a big change in some lit zone (≥ 15 points of brightness, or ≥ 25° of hue between saturated colors): sent as soon as the strip is free, as before;
- *gradual* — everything else: sent only once it adds up since the last send (**Equilibrada**, the default: 6 points of brightness, 10° of hue or 10 of saturation; **Rápida**: 10 / 18° / 15) or after 2 s (Rápida: 4 s), so a fade always ends exactly on its final value. An unchanged picture is resent every 4 s (Rápida: 6 s) instead of every `keepalive_s`.
- **Suave** is exactly the behaviour until 5.6 (every step sent).

In the test video (slow changes, a cut every ~3 s, 395 ms writes) the strip was busy 97 % of the slow stretches with Suave and cuts waited 149 ms on average before their write started; with Equilibrada 17 % and 24 ms; with Rápida ~0 % and 2 ms, with 74 → 19 → 10 writes. The price: slow fades move in steps of a few points instead of 1-point steps. **Suavizado** and the trails are not changed by this selector. Saved as `response` (`"fast"` / `"balanced"` / `"smooth"`) under `tuning`; `python tools/test_response.py` checks it. The `[stats]` line (and the statistics text in the window) now shows `busy=` — the share of time a write was in flight for each device — and `urgent_wait=`, how long the last urgent change waited before its write started.

**Suavizado:** the **Suavizado** selector (`Nada`, `Bajo`, `Medio` — default —, `Alto`) applies a low-pass filter per segment/bulb, in real time units so it does not depend on how fast the strip answers: gradual changes and noise are smoothed, scene cuts (detected at the capture rate) are applied at once. Hue is averaged on the color circle, so red↔magenta never fades through green. Changes apply instantly while running.

**Statistics:** the **Mostrar estadísticas** checkbox shows a one-line timing summary in the window and logs it about once per second as `[stats]` (capture backend, FPS, capture/compute p50/p95, send time and rate per device, frame age, dropped/skipped frames, errors). It is on by default when running from source and off in the exe.

**Device problems:** if one device stops answering (unplugged, out of Wi-Fi range), the others keep syncing; after 20 s a non-blocking notice "La luz 192.168.1.40 no responde; se sigue probando…" is shown and TapsyncSHP keeps retrying every 2 s (with a full reconnect), switching it back on by itself when it returns. The same goes for a device that does not answer when the sync starts, except when it rejects the login: that is reported at once and not retried. Time the PC spends suspended does not count towards the 20 s. Only when **all** devices have had no successful update for 20 s does TapsyncSHP stop and show "TapsyncSHP perdió el control de todas las luces…". On **Detener** / **Salir** every device is switched off, or left as it was (see **Al detener**), at most 3 s each, in parallel.

TapsyncSHP stores these files next to the executable:

| File | Purpose |
|---|---|
| `.env` | Tapo credentials (local only, never uploaded) |
| `tapo_devices.json` | Device and display configuration plus the options above (see below) |
| `tapo_devices.json.bak` | Copy of the last saved configuration, used by itself if the file above is damaged (e.g. a mistake when editing it by hand) |
| `tapsyncshp.log` | Only in the exe (no console): rotating log, max 1 MB × 3 files (`tapsyncshp.log`, `.1`, `.2`) |

`tapo_devices.json` keys (every key is optional; missing keys use the default, and files from older versions — just `monitor` + `devices`, or even the original flat list of devices — still load):

| Key | Default | Meaning |
|---|---|---|
| `monitor` | `0` | Display index in the **Pantalla** selector |
| `devices` | `[]` | List of `{"ip", "type", "edge", "mappings", "mac"}` (`mac` lets TapsyncSHP find the device again when its IP changes): `type` is `L920`/`L930`/`L530`/`L535`/`L630`/`Generic`; `edge` (bulbs) is `all`/`top`/`bottom`/`left`/`right`; `mappings` (strips) is a list of `{"start", "end", "edge", "reverse"}` segment ranges |
| `show_stats` | `true` from source, `false` in the exe | **Mostrar estadísticas** checkbox |
| `letterbox` | `{"mode": "auto"}` | `{"mode": "off" \| "preset:<ratio>" \| "custom" \| "auto", "top", "bottom", "left", "right"}`, side fractions 0–0.45 (used by `custom`) |
| `capture` | `"auto"` | `"auto"` \| `"dxgi"` \| `"gdi"` |
| `tuning` | see below | Advanced, edited by hand (except `smoothing`) |

`tuning` fields: `smoothing` (`"off"`/`"low"`/`"medium"`/`"high"`, default `"medium"`), `hue_eps` (4.0°) and `sv_eps` (3.0 %) — smaller color changes are not sent —, `keepalive_s` (2.0, resend the last color this often even if nothing changed), `win_timer_1ms` (`true`, 1 ms Windows timer resolution while syncing) `boost_priority` (`true`, above-normal process priority while syncing), `gamma` (1.4, strip brightness curve: 1.0 = linear, higher = darker shadows, 0.5-3.0) and `fixed_effect_id` (`true`, reuse one effect id per strip; `false` = a new random id per frame), `mode` (`"video"`/`"soft"`/`"music"`, set by the **Modo** selector), `music_effect` / `music_palette` (set by **Efecto** / **Paleta**), `music_lead` (0.8), `xmas_scene` (set by **Efecto** in the Christmas mode), `soft_s` (0.8) and `soft_blur` (1.5) for the soft mode — higher = slower / more mixing between segments —, `trail_s` (0.5, strips: seconds a segment takes to fade out after a moving object leaves it; 0 = off), `spread` (1.0, strips: how much bright segments spill onto dark neighbours; 0 = off), `column_blend` (0.0, spatial blend of the 12 columns: side weight of a [a, 1-2a, a] kernel, 0-0.45), `column_overlap` (0.1, window overlap of column segments, 0-0.5; the borders use 0.5), `column_spread` (0.0, spill in the columns; 1.0 = like the borders), `column_trail_s` (0.25, longest trail in the columns), `hold_flashes` (`true`, **Retener destellos**), `color_weighting` (`"natural"`/`"vivid"`, **Colores**), `response` (`"fast"`/`"balanced"`/`"smooth"`, default `"balanced"`, **Respuesta**), `hw_transition` (`false`, experimental: strips fade between frames by themselves, slower) and `transition_ms` (350, length of that fade; whole-scene cuts always use 0), `max_brightness` (100, **Brillo máximo**), `on_stop` (`"off"`/`"restore"`, **Al detener**) and `natural_whites` (`true`, **Blancos naturales**).

**Logging / debugging:** messages go to the console when running from source (and to `tapsyncshp.log` in the exe). Set the environment variable `TAPSYNCSHP_DEBUG=1` to also log debug details (timer/priority tweaks, retry attempts) and the `[stats]` line even when the checkbox is off:

```powershell
$env:TAPSYNCSHP_DEBUG = "1"; python TapsyncSHP.py
```

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│  Main Thread (PyQt6 event loop)                              │
│                                                              │
│  ┌─────────────┐  ┌──────────────┐  ┌────────────────────┐  │
│  │  MainWindow  │  │  TrayIcon    │  │  CredentialsDialog │  │
│  │  (glass UI)  │  │  (context    │  │  (.env read/write) │  │
│  │              │  │   menu)      │  │                    │  │
│  └──────┬───────┘  └──────┬───────┘  └────────────────────┘  │
│         │                 │                                   │
│         ▼                 ▼                                   │
│  ┌──────────────────────────────────────┐                    │
│  │  AmbilightController (QObject)       │                    │
│  │  pyqtSignal bridge for thread safety │                    │
│  └──────────────┬───────────────────────┘                    │
│                 │ threading.Event (stop)                      │
│                 │ pyqtSignal (status)                         │
├─────────────────┼────────────────────────────────────────────┤
│  Worker Thread  │                                            │
│                 ▼                                             │
│  ┌──────────────────────────────────────────────────────┐    │
│  │  asyncio.run(_run)                                   │    │
│  │   • device_sender task per device (1 req in flight)  │    │
│  │   • supervisor: [stats] + 20 s lost-control check    │    │
│  └──────────────▲───────────────────────────────────────┘    │
│                 │ LatestFrame (single slot, newest wins)      │
│  ┌──────────────┴───────────────────────────────────────┐    │
│  │  Capture Thread (_capture_loop, ≤ MAX_CAPTURE_FPS)   │    │
│  │   DXGI/GDI grab → SamplingPlan.compute → FrameColors │    │
│  └──────────────────────────────────────────────────────┘    │
└──────────────────────────────────────────────────────────────┘
```

**Modules:** `TapsyncSHP.py` (entry point) · `gui.py` (main window, dialogs, tray) · `zones.py` (zone mapping dialog) · `engine.py` (capture loop and device senders, no widgets) · `settings.py` (paths, logging, config and `.env`) · `color.py` (color pipeline) · `capture.py` + `gpu.py` + `hdr.py` (DXGI/GDI capture, shrinking on the graphics card, HDR conversion) · `lights.py` (state, whites and health of a light) · `instance.py` (one copy at a time) · `discovery.py` (finding lights on the LAN) · `letterbox.py`, `audio.py`, `music.py`, `xmas.py`.

**Key design decisions:**

- **Threaded async worker** — device I/O runs `asyncio.run()` on a daemon thread to avoid blocking the Qt event loop, with `pyqtSignal` bridging status updates back to the UI thread safely
- **Pipelined capture and send** — a dedicated capture thread computes colors continuously and publishes them to a single-slot mailbox (`LatestFrame`); each device has its own asyncio task that always sends the newest frame, so a slow or offline device never slows capture or the other devices
- **Win32 composition API** — the glass effect uses `ctypes` to call `SetWindowCompositionAttribute` with `ACCENT_ENABLE_BLURBEHIND`, a technique that bypasses Qt's compositor entirely for native Windows acrylic
- **Single-pass vectorized color math** (`color.py`) — each frame is area-reduced (stride 4 + 4×4 block mean → ~120×67 cells at 1080p, computing only the cells the configured devices use), converted to HSV once, and every strip segment is aggregated at once with `np.add.reduceat` over segment bounds precomputed in a `SamplingPlan`; averaging 16 samples per cell removes the single-pixel flicker of plain stride sampling, at ~1–2 ms per frame. `tools/compare_color.py` compares it against the previous algorithm and prints live `[stats]`
- **Lost-control detection** — rather than crashing on a single device timeout, each device tracks its last successful send (a session refresh doesn't count) and is retried independently; the controller only stops (notifying the user) when every device has gone more than 20 s (`ALL_DEVICES_LOST_S`) without one
- **Bounded shutdown** — `stop(join=True)` never blocks the GUI for more than 2 s; a run that is still switching devices off finishes in the background and the next Start waits for it on its own thread

## Supported Devices

| Model | Type |
|---|---|
| Tapo L920 | LED light strip |
| Tapo L930 | LED light strip |
| Tapo L530 | Smart bulb |
| Tapo L535 | Smart bulb |
| Tapo L630 | Smart bulb |
| Generic | Any Tapo-compatible device |

## Building from Source

**Prerequisites:** Python 3.12+

```powershell
pip install -r requirements.txt ruff
.\build.ps1               # lint + every check + exe; stops if anything fails
.\build.ps1 -Installer    # also the installer (needs Inno Setup 6) and the portable zip
```

Output: `dist/TapsyncSHP/TapsyncSHP.exe` with its dependencies in `dist/TapsyncSHP/_internal/`.
`.env`, `tapo_devices.json` and `tapsyncshp.log` are created next to `TapsyncSHP.exe`.

- **Version info:** the exe's file properties (version, description, GPL-3.0 notice) come from
  `version_info.txt`. Bump `filevers`/`prodvers` and the `FileVersion`/`ProductVersion` strings there
  for each release.
- **UPX (optional):** if `upx` is on the `PATH` the build compresses binaries with it; otherwise UPX
  is skipped automatically. To use it, download it from <https://upx.github.io/> and add its folder
  to the `PATH`.
- **Warnings:** check `build/TapsyncSHP/warn-TapsyncSHP.txt`. Entries for `numpy._core.*`,
  `ctypes._C*`, `tapo.ApiClient` / `tapo.requests.*` (classes exported by the native `tapo`
  module) and `IPython` (only used by `dotenv.ipython`) are harmless.

### Checks

```bash
pip install ruff
ruff check .                        # lint (config in ruff.toml)
python tools/run_tests.py           # every check below (build.ps1 and CI run this)
python tools/test_letterbox.py      # black-bar detector
python tools/test_hdr.py --live     # HDR conversion (+ real desktop duplication)
python tools/test_controller.py     # Start/Stop cycles, device outage/reconnect, config formats (fake devices)
python tools/compare_color.py       # color algorithm vs. the original one
python tools/test_zigzag_color.py   # 12-column colors, "Vivos" and "Retener destellos" (fake strip)
python tools/test_response.py       # "Respuesta": channel busy time and cut delay (fake strip)
python tools/test_reliability.py    # suspend, damaged config, lights missing at start, passwords (fake lights)
python tools/test_daily.py          # one copy, start with Windows, stop, brightness, whites, Spanish (fake lights)
python tools/test_capture.py --live # shrinking on the graphics card (+ the real card and desktop: monitor on)
```

### Automated Releases

Every push runs the lint and the checks on GitHub Actions. Pushing a version tag also builds the exe and the installer and publishes a GitHub Release:

```bash
git tag v1.0.0
git push origin v1.0.0
```

The tag must match `APP_VERSION` in `settings.py`. Running the workflow by hand (*Actions → Build & Release → Run workflow*) builds the same files into a **draft** release, without publishing anything.

## Tech Stack

| Layer | Technology |
|---|---|
| GUI | PyQt6 with Windows acrylic blur via Win32 API |
| Screen capture | DXGI Desktop Duplication via `bettercam` + `comtypes`, GDI fallback via MSS |
| Image processing | NumPy (area downsampling + vectorized HSV + `reduceat` segment aggregation) |
| Device control | Tapo Python SDK (async, local network) |
| Packaging | PyInstaller (single-folder build) + Inno Setup installer |
| CI/CD | GitHub Actions (checks on every push, tag-triggered build + release) |

## Support the project

TapsyncSHP is free and open source, made in spare time. If it makes your setup better and you want to give something back, any amount helps keep it updated for new Tapo models and firmware:

- ☕ **Donate on Ko-fi:** [ko-fi.com/tapsyncshp](https://ko-fi.com/tapsyncshp) — any amount, one-off or monthly
- 🧉 **Desde Argentina, en pesos:** [cafecito.app/tapsyncshp](https://cafecito.app/tapsyncshp) (Mercado Pago o transferencia)
- ⭐ **Star the repo** — it helps other Tapo owners find it
- 🐞 **Report bugs and share your setup** in [Issues](../../issues) (which model, how the strip is laid out)

The **Apoyar ♥** button in the app and in the tray menu opens this section.

## Contributing

Pull requests, bug reports, and feature suggestions are welcome. Open an issue or submit a PR.

All contributions must be compatible with the GPL-3.0 license.

## License

Copyright (C) 2025 Plazor (original TapoSync)
Copyright (C) 2026 TapsyncSHP contributors (modifications)

TapsyncSHP is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the [GNU General Public License](LICENSE) for more details.

## Disclaimer

TapsyncSHP is an independent project and is not affiliated with, endorsed by, or connected to TP-Link, Tapo, or HP Inc. All trademarks and product names are the property of their respective owners.
