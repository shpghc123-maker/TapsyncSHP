"""
What a Tapo light tells about itself, and what is done with it:

- LightState: how it was before the sync, to leave it that way on Stop
- Health: Wi-Fi signal and overheating, for the line under the status
- white_kelvin / WhiteSwitch: near-gray colors as white light on bulbs
"""

import asyncio
import colorsys
import logging
from dataclasses import dataclass

from tapo.requests import LightingEffectPreset, SegmentEffectPreset

log = logging.getLogger("tapsyncshp.lights")

EFFECT_ID_PREFIX = "7a906f5fc0d84e2b9d31"   # + device index -> 32 hex chars: our own effects
OUR_EFFECTS = ("TapsyncSHP", "Preview")
INFO_TIMEOUT_S = 3.0

KELVIN_MIN, KELVIN_MAX = 2500, 6500     # what the bulbs accept
WHITE_TYPES = {"L530", "L535", "L630"}  # bulbs with white LEDs
WHITE_IN_SAT = 12.0     # percent; below this a color is shown with the white LEDs ...
WHITE_OUT_SAT = 18.0    # ... until it goes above this (no flipping back and forth in between)

RSSI_GOOD, RSSI_FAIR = -60, -70         # dBm


@dataclass(frozen=True)
class LightState:
    """How a light was when TapsyncSHP took it over."""
    on: bool
    brightness: int | None = None
    hue: int | None = None
    saturation: int | None = None
    color_temp: int | None = None
    effect: object = None       # tapo effect to send again, if one was running
    ours: bool = False          # it still showed a sync that never ended (crash): nothing to go back to


@dataclass(frozen=True)
class Health:
    rssi: int | None = None     # dBm
    overheated: bool = False


def _int(value):
    return int(value) if isinstance(value, (int, float)) else None


def _preset(name):
    """The tapo preset called ``name`` ("Bubbling Cauldron" -> BubblingCauldron), or None."""
    key = "".join(ch for ch in str(name) if ch.isalnum()).lower()
    for presets in (LightingEffectPreset, SegmentEffectPreset):
        for attr in dir(presets):
            if not attr.startswith("_") and attr.lower() == key:
                return getattr(presets, attr)
    return None


def state_of(info):
    """LightState from a tapo device info."""
    on = bool(info.device_on)
    state = LightState(on, _int(info.brightness), _int(info.hue), _int(info.saturation), _int(info.color_temp))
    running = getattr(info, "lighting_effect", None)
    if not on or running is None or not running.enabled:
        return state
    if str(running.id).startswith(EFFECT_ID_PREFIX) or running.name in OUR_EFFECTS:
        return LightState(on, ours=True)
    # The whole effect is only reported as the light's default state; the running one is a summary
    default = getattr(getattr(info, "default_states", None), "state", None)
    full = getattr(default, "lighting_effect", None)
    if full is not None and full.id == running.id and full.sequence:
        effect = full.with_enabled(True).with_brightness(running.brightness)
    else:
        effect = None if running.is_custom else _preset(running.name)
    if effect is not None:
        return LightState(on, running.brightness, effect=effect)
    # An effect made in the Tapo app that the light does not describe: its main color
    log.info("The effect %r cannot be read back: its main color will be used", running.name)
    colors = [c for c in (running.display_colors or []) if len(c) >= 2]
    if colors:
        return LightState(on, running.brightness, int(colors[0][0]), int(colors[0][1]))
    return state


def health_of(info):
    return Health(_int(getattr(info, "rssi", None)), bool(getattr(info, "overheated", False)))


async def read_info(dev):
    """(LightState, Health) of a light; None for each one it does not tell."""
    try:
        info = await asyncio.wait_for(dev.get_device_info(), INFO_TIMEOUT_S)
    except Exception as e:
        log.debug("Device info not available: %s", str(e) or type(e).__name__)
        return None, None
    try:
        state = state_of(info)
    except Exception as e:
        log.warning("Could not understand the state of the light: %s", e)
        state = None
    return state, health_of(info)


async def restore(dev, state):
    """Leave a light as ``state`` says; off when it is not known."""
    if state is None or state.ours:
        await dev.off()
        return
    if state.on and state.effect is not None:
        segments = isinstance(state.effect, SegmentEffectPreset)
        await (dev.set_segment_effect if segments else dev.set_lighting_effect)(state.effect)
        return
    params = dev.set()
    if state.color_temp and KELVIN_MIN <= state.color_temp <= KELVIN_MAX:
        params = params.color_temperature(state.color_temp)
    elif state.hue is not None and state.saturation is not None:
        params = params.hue_saturation(min(max(state.hue, 0), 360), min(max(state.saturation, 1), 100))
    elif not state.on:
        await dev.off()
        return
    if state.brightness:
        params = params.brightness(min(max(state.brightness, 1), 100))
    if not state.on:
        # Its color goes back too: it is what shows the next time it is switched on
        params = params.off()
    await params.send(dev)


def white_kelvin(hue, saturation):
    """Color temperature that looks like a near-gray screen color (warm tints lower, cold higher)."""
    if saturation <= 1:     # the lowest one the lights take: a pure gray, whatever its hue says
        saturation = 0.0
    rgb = colorsys.hsv_to_rgb((float(hue) % 360.0) / 360.0, min(max(float(saturation), 0.0), 100.0) / 100.0, 1.0)
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb)
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    # McCamy's approximation of the correlated color temperature
    cx, cy = x / (x + y + z), y / (x + y + z)
    n = (cx - 0.3320) / (0.1858 - cy)
    kelvin = 449.0 * n ** 3 + 3525.0 * n ** 2 + 6823.3 * n + 5520.33
    return int(min(max(round(kelvin / 100.0) * 100, KELVIN_MIN), KELVIN_MAX))


class WhiteSwitch:
    """Whether a bulb shows the current color with its white LEDs (with hysteresis)."""

    def __init__(self):
        self.white = False

    def update(self, saturation):
        self.white = saturation <= WHITE_OUT_SAT if self.white else saturation < WHITE_IN_SAT
        return self.white


def describe_health(name, health):
    """"L930 192.168.0.5: señal buena (−52 dBm)" for the line under the status."""
    if health.rssi is None:
        text = "señal desconocida"
    else:
        level = "buena" if health.rssi >= RSSI_GOOD else "regular" if health.rssi >= RSSI_FAIR else "débil"
        text = f"señal {level} (\u2212{abs(health.rssi)} dBm)"
    return f"{name}: {text}" + (" · ¡sobrecalentada!" if health.overheated else "")
