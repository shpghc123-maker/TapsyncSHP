"""
Find Tapo lights on the local network, so a device can be followed by its MAC
address when the router hands it a new IP (DHCP).

Uses tapo's raw discovery (a UDP broadcast the devices answer without any
login), so no credentials leave the PC and nothing beyond the LAN is contacted.
"""

import asyncio
import logging
from dataclasses import dataclass

from tapo import ApiClient

log = logging.getLogger("tapsyncshp.discovery")

BROADCAST = "255.255.255.255"
DEFAULT_TIMEOUT_S = 3


@dataclass(frozen=True)
class FoundDevice:
    ip: str
    model: str        # as reported, e.g. "L930-5(EU)"
    mac: str          # normalized "AA-BB-CC-DD-EE-FF"
    device_type: str  # e.g. "SMART.TAPOBULB"

    def matches_type(self, known_types):
        """The entry of known_types this model belongs to ("L930-5(EU)" -> "L930"), or None."""
        model = self.model.upper()
        for typ in sorted(known_types, key=len, reverse=True):
            if typ != "Generic" and model.startswith(typ.upper()):
                return typ
        return None

    def label(self):
        return f"{self.model} · {self.ip} · {self.mac}"


def normalize_mac(mac):
    """'aa:bb:cc:12:34:56' / 'AABBCC123456' / 'aa-bb-cc-...' -> 'AA-BB-CC-12-34-56' ('' if invalid)."""
    hexdigits = "".join(ch for ch in str(mac or "") if ch.isalnum()).upper()
    if len(hexdigits) != 12 or any(ch not in "0123456789ABCDEF" for ch in hexdigits):
        return ""
    return "-".join(hexdigits[i:i + 2] for i in range(0, 12, 2))


def parse_raw(ip, message):
    """FoundDevice from one raw discovery answer, or None if it is not usable."""
    if not isinstance(message, dict):
        return None
    result = message.get("result", message)
    if not isinstance(result, dict):
        return None
    mac = normalize_mac(result.get("mac"))
    ip = str(result.get("ip") or ip or "")
    if not mac or not ip:
        return None
    return FoundDevice(ip=ip, model=str(result.get("device_model") or "?"), mac=mac,
                       device_type=str(result.get("device_type") or ""))


async def discover(timeout_s=DEFAULT_TIMEOUT_S, target=BROADCAST):
    """All Tapo devices answering a broadcast within timeout_s, one per MAC, sorted by IP."""
    found = {}
    try:
        results = await ApiClient.discover_devices_raw(target, int(max(1, min(60, timeout_s))))
        async for maybe in results:
            try:
                raw = maybe.get()
                dev = parse_raw(raw.ip, raw.message)
            except Exception as e:  # one bad answer must not hide the others
                log.debug("Discovery: unreadable answer: %s", e)
                continue
            if dev:
                found[dev.mac] = dev
    except Exception as e:
        log.warning("Discovery failed: %s", e)
    return sorted(found.values(), key=lambda d: tuple(int(p) if p.isdigit() else 0 for p in d.ip.split(".")))


def discover_sync(timeout_s=DEFAULT_TIMEOUT_S):
    """discover() for code that is not async (runs its own event loop; call off the GUI thread)."""
    return asyncio.run(discover(timeout_s))
