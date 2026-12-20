"""Checks for the music mode (no sound card, no hardware): analysis, effects, sender.

    python tools/test_music.py
"""

import asyncio
import itertools
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

import audio  # noqa: E402
import music  # noqa: E402

RATE = 48000
failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def song(seconds, bpm=120.0, tone=440.0, kick=True, gain=0.05, seed=0):
    """Mono test music: a steady tone, a kick drum on every beat and a little noise."""
    t = np.arange(int(RATE * seconds)) / RATE
    x = gain * 0.3 * np.sin(2 * np.pi * tone * t)
    x += np.random.default_rng(seed).normal(0, gain * 0.02, len(t))
    if kick:
        n = int(0.12 * RATE)
        tt = np.arange(n) / RATE
        hit = gain * 1.2 * np.sin(2 * np.pi * (55 + 70 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 22)
        for b in np.arange(0.3, seconds - 0.15, 60.0 / bpm):
            i = int(b * RATE)
            x[i:i + n] += hit[:len(x) - i]
    return x.astype(np.float32)


def with_claps(x, times, gain=0.05, seed=1):
    """Add hand-clap-like bursts (filtered noise, 1-6 kHz) at ``times`` seconds."""
    rng = np.random.default_rng(seed)
    n = int(0.06 * RATE)
    for t in times:
        burst = rng.normal(0, 1, n)
        spec = np.fft.rfft(burst)
        f = np.fft.rfftfreq(n, 1 / RATE)
        spec[(f < 1000) | (f > 6000)] = 0
        burst = np.fft.irfft(spec, n) * np.exp(-np.arange(n) / RATE * 60)
        burst *= gain * 2.0 / np.abs(burst).max()
        i = int(t * RATE)
        x[i:i + n] += burst[:len(x) - i].astype(np.float32)
    return x


def analyze(x, chunk=480):
    an = audio.MusicAnalyzer(RATE)
    out = []
    for k in range(0, len(x), chunk):
        out += an.push(x[k:k + chunk])
    return out


def test_analyzer():
    print("Analysis:")
    for bpm in (90.0, 120.0, 140.0):
        f = analyze(song(12, bpm))[-1]
        got = 60.0 / f.period if f.period else 0
        check(abs(got - bpm) < 2.5 and f.confidence >= 0.5, f"{bpm:.0f} BPM song -> {got:.1f} BPM (confidence {f.confidence:.2f})")
    quiet = analyze(song(8, 120, gain=0.004))[-1]
    loud = analyze(song(8, 120, gain=0.4))[-1]
    check(abs(quiet.level - loud.level) < 0.35 and loud.beats >= 12 and quiet.beats >= 12,
          f"automatic gain: quiet and loud songs both react ({quiet.level:.2f} / {loud.level:.2f}, beats {quiet.beats}/{loud.beats})")
    low = analyze(song(3, tone=80, kick=False))[-1].bands
    high = analyze(song(3, tone=6000, kick=False))[-1].bands
    check(np.argmax(low) < 4 and np.argmax(high) > 10, f"bands follow pitch (80 Hz -> band {np.argmax(low)}, 6 kHz -> band {np.argmax(high)})")
    silent = analyze(np.zeros(RATE * 2, dtype=np.float32))[-1]
    check(silent.silent and silent.level == 0 and silent.bands.max() == 0, "silence is silent")
    f = analyze(song(12, 120))[-1]
    ph, beats = audio.beat_phase(f, f.last_beat_t + 2.0 + 0.1)
    check(abs(ph - 0.2) < 0.05 and beats == f.beats + 4, f"beat prediction 2.1 s ahead: phase {ph:.2f}, +{beats - f.beats} beats")


def test_hits():
    print("Hits (kick / clap):")
    claps = np.arange(0.55, 7.8, 1.0)          # on the off-beats of a 120 BPM kick
    feats = analyze(with_claps(song(8, 120), claps))
    kicks = [f.t for f in feats if f.hit == "kick"]
    got = [f.t for f in feats if f.hit == "clap"]
    found = sum(any(abs(g - c) < 0.05 for g in got) for c in claps)
    check(len(kicks) >= 14 and found >= len(claps) - 1 and len(got) <= len(claps) + 1,
          f"kicks {len(kicks)} and claps {found}/{len(claps)} found ({len(got)} clap hits in total)")
    steady = analyze(song(4, tone=440, kick=False))
    check(sum(bool(f.hit) for f in steady) <= 1, "a steady tone is not a hit")


def run_effect(effect, palette, x, mapped=None, lead=0.0, render_every=0.27):
    mapped = np.r_[np.ones(43, bool), np.zeros(7, bool)] if mapped is None else mapped
    vis = music.MusicVisualizer(mapped)
    feats = analyze(x)
    frames, next_t = [], 0.3
    for k, f in enumerate(feats):
        vis.advance([f])
        if f.t >= next_t:
            frames.append((f.t, *vis.render(effect, palette, f, f.t, lead=lead)))
            next_t += render_every
    return frames


def test_effects():
    print("Effects:")
    x = song(6, 120)
    bad = []
    for effect in music.EFFECT_KEYS:
        for palette in music.PALETTE_KEYS:
            frames = run_effect(effect, palette, x)
            vals = np.array([v for _, v, _ in frames])
            offs = np.array([o for _, _, o in frames])
            ok = (vals.shape[1:] == (50, 3) and np.all(vals[..., 2] >= 0) and np.all(vals[..., 2] <= 100)
                  and np.all(vals[..., 1] >= 1) and np.all(vals[..., 0] >= 0) and np.all(vals[..., 0] < 360)
                  and offs[:, 43:].all())
            moving = np.ptp(vals[:, :43, 2], axis=0).max() > 15
            if not (ok and moving):
                bad.append(f"{effect}/{palette}: valid={ok} moves={moving}")
    check(not bad, f"{len(music.EFFECT_KEYS)} effects x {len(music.PALETTE_KEYS)} palettes: valid colors, "
          f"unmapped rows off, react to music {bad or ''}")

    v = run_effect("ecualizador", "arcoiris", song(3, tone=80, kick=False))[-1][1][:43, 2]
    check(v[20:23].mean() > 3 * max(v[:3].mean(), v[-3:].mean(), 1), "equalizer: bass lights the middle, not the ends")
    v = run_effect("ecualizador", "arcoiris", song(3, tone=12000, kick=False))[-1][1][:43, 2]
    check(min(v[:3].mean(), v[-3:].mean()) > 3 * max(v[20:23].mean(), 1), "equalizer: treble lights the ends")

    h = np.concatenate([run_effect("ecualizador", "fuego", song(4, 120))[-1][1][:43, 0]])
    check(np.all((h <= 60) | (h >= 355)), "fire palette stays red-orange-yellow")

    # Beat effect drawn ahead: rendering for "now + lead" should be bright when that moment is a beat
    feats = analyze(song(10, 120))
    vis = music.MusicVisualizer(np.ones(43, bool))
    vis.advance(feats)
    f = feats[-1]
    period = f.period
    next_beat = f.last_beat_t + period * np.ceil((f.t - f.last_beat_t) / period + 1e-9)
    lead = next_beat - f.t
    on = vis.render("pulso", "neon", f, f.t, lead=lead)[0][:, 2].mean()
    mid = vis.render("pulso", "neon", f, f.t, lead=lead + period / 2)[0][:, 2].mean()
    check(on > 85 and mid < on - 30, f"pulse lands on the predicted beat ({on:.0f} on the beat, {mid:.0f} between beats)")

    # Hit waves: leave the middle and travel to both ends, symmetric, color changing
    x = np.r_[song(1, 120, kick=False), with_claps(np.zeros(RATE * 2, np.float32), [0.2])]
    feats = analyze(x)
    hit_t = next(f.t for f in feats if f.hit == "clap")
    vis = music.MusicVisualizer(np.ones(43, bool))
    vis.advance(feats)
    peaks, hues = [], []
    for dt in (0.05, 0.25, 0.5, 0.75):
        out = vis.render("golpes", "arcoiris", feats[-1], hit_t + dt)[0]
        v = out[:, 2]
        left, right = int(np.argmax(v[:21])), int(np.argmax(v[22:])) + 22
        peaks.append((left, right, round(v.max())))
        hues.append(out[right, 0])
    sym = all(abs((21 - lft) - (rgt - 21)) <= 1 for lft, rgt, _ in peaks)
    outward = all(a[0] > b[0] and a[1] < b[1] for a, b in itertools.pairwise(peaks))
    check(sym and outward and peaks[0][2] > 60,
          f"a hit sends two waves from the middle to the ends: {[(lft, rgt) for lft, rgt, _ in peaks]}")
    check(np.ptp(hues) > 20, f"the wave changes color as it travels (hue {np.round(hues).astype(int).tolist()})")
    later = vis.render("golpes", "arcoiris", feats[-1], hit_t + 2.0)[0][:, 2]
    check(later.max() < 15, f"the wave is gone after it reaches the ends ({later.max():.0f})")

    vis = music.MusicVisualizer(np.ones(43, bool))
    feats = analyze(np.r_[song(2, 120), np.zeros(RATE * 3, np.float32)])
    vis.advance(feats)
    v = vis.render("ecualizador", "arcoiris", feats[-1], feats[-1].t)[0][:, 2]
    check(0 < v.max() <= music.IDLE_V, f"silence: dim glow ({v.max():.1f} %), not black or full")

    feats = analyze(song(3, 120))
    vis = music.MusicVisualizer(np.ones(43, bool))
    vis.advance(feats)
    screen = (np.tile([200.0, 80.0, 60.0], (43, 1)), np.zeros(43, bool))
    out = vis.render("pantalla", "arcoiris", feats[-1], feats[-1].t, screen=screen)[0]
    check(np.allclose(out[:, 0], 200) and 0 < out[:, 2].max() <= 60, "screen effect keeps the screen colors, pumped")
    out = vis.render("ecualizador", "pantalla", feats[-1], feats[-1].t, screen=screen)[0]
    check(np.allclose(out[out[:, 2] > 1, 0], 200, atol=1), "screen palette takes the screen hue")

    bulb = music.MusicVisualizer(np.ones(1, bool))
    bulb.advance(feats)
    out = bulb.render("pulso", "arcoiris", feats[-1], feats[-1].t)[0]
    check(out.shape == (1, 3) and out[0, 2] > 0, "bulbs (one row) work too")


class FakeCapture:
    rate = RATE

    def __init__(self):
        self.x = song(30, 120, gain=0.08)
        self.pos = 0
        self.t0 = None

    def open(self):
        self.t0 = time.perf_counter()

    def read(self):
        upto = min(len(self.x), int((time.perf_counter() - self.t0) * RATE))
        out, self.pos = self.x[self.pos:upto], max(self.pos, upto)
        return out

    def close(self):
        pass


def test_engine():
    print("Audio engine:")
    want = [True]
    eng = audio.AudioEngine(lambda: want[0], capture_factory=FakeCapture)
    eng.start()
    time.sleep(3.5)
    f = eng.latest()
    check(f.beats >= 5 and not f.silent and len(eng.since(f.t - 1.0)) > 50,
          f"thread analyzes in real time ({f.beats} beats, {len(eng.since(f.t - 1.0))} steps in the last second)")
    want[0] = False
    time.sleep(0.6)
    check(eng.latest().silent, "leaving the music mode releases the device")
    eng.stop()


def test_sender():
    print("Sender in music mode (fake strip, frozen screen):")
    import engine
    import gui
    import settings

    sent = []

    class Dev:
        async def on(self):
            pass

        off = refresh_session = on

        async def set_segment_effect(self, effect):
            await asyncio.sleep(0.25)          # like a real L930
            sent.append((time.perf_counter(), [st[2] for st in effect.states]))

    class Client:
        def __init__(self, *_):
            pass

        async def l930(self, _ip):
            return Dev()

    class Cap:
        name, fallback_reason, retry_dxgi = "gdi", None, False

        def __init__(self):
            self.n = 0

        def grab(self, timeout_ms=0):
            self.n += 1
            img = np.full((360, 640, 3), 90, np.uint8)
            return img if self.n < 3 else None

        def close(self):
            pass

    real_engine = engine.AudioEngine
    saved = engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning
    engine.ApiClient, engine.get_credentials = Client, lambda: ("a@b.c", "fake")
    settings.capture.create_capture = lambda *_: Cap()
    engine.load_tuning = lambda: {**settings.DEFAULT_TUNING, "mode": engine.MODE_MUSIC, "music_effect": "pulso"}
    engine.AudioEngine = lambda wanted: real_engine(wanted, capture_factory=FakeCapture)
    try:
        app = gui.QApplication.instance() or gui.QApplication([])  # noqa: F841
        ctl = engine.AmbilightController()
        ctl.start([{"ip": "10.0.0.1", "type": "L930", "edge": "all",
                    "mappings": [{"start": 0, "end": 42, "edge": "bottom"}]}])
        time.sleep(5.0)
        ctl.set_music_effect("ecualizador")
        time.sleep(1.5)
        ctl.stop(join=True)
    finally:
        engine.ApiClient, settings.capture.create_capture, engine.get_credentials, engine.load_tuning = saved
        engine.AudioEngine = real_engine
    rate = len(sent) / 6.5
    v = np.array([s[1][:43] for s in sent])
    pulses = v[: int(len(v) * 5 / 6.5), 20]
    check(rate > 3.0, f"keeps sending with a frozen screen ({rate:.1f} per second)")
    check(np.ptp(pulses) > 40, f"the strip pulses with the music (V {pulses.min():.0f}-{pulses.max():.0f})")
    check(np.ptp(v[-3:, :43], axis=1).max() > 10, "effect changed while running (equalizer is not uniform)")
    check(all(s[1][45] == 1 for s in sent), "unmapped segments stay off")


if __name__ == "__main__":
    test_analyzer()
    test_hits()
    test_effects()
    test_engine()
    test_sender()
    print("\nAll music checks passed" if not failures else f"\n{len(failures)} FAILED")
    sys.exit(bool(failures))
