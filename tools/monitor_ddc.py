"""Control external monitors over DDC/CI (brightness, power).

Why: a render is unattended for hours on the same screen. Dimming the panel via
DDC/CI keeps the display LINK fully up (no topology change, no resolution drop),
so CS2 keeps presenting — unlike switching the monitor off at the wall, which on
some panels drops DP/HDMI and makes Windows renegotiate the desktop mid-render.

WARNING (measured 2026-11-13 on the Philips Evnia): sending DDC standby
(VCP 0xD6) can leave the panel's DDC channel wedged — afterwards every call
fails with "GetBrightness=False caps=False vcp0x10=None" even though Windows
still sees the display. Recovery is a physical power cycle (button off, ~10 s,
on) or re-seating the display cable. Prefer brightness 0 over standby if you
need the DDC controls to keep working.

Usage:
    python tools/monitor_ddc.py list
    python tools/monitor_ddc.py brightness <index> <0-100>
    python tools/monitor_ddc.py step <index> <+/-delta>
    python tools/monitor_ddc.py power <index> <on|standby|off>
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

VCP_BRIGHTNESS = 0x10
VCP_POWER = 0xD6
POWER_MODES = {"on": 1, "standby": 4, "off": 5}

user32 = ctypes.windll.user32
dxva2 = ctypes.windll.dxva2


class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [("hPhysicalMonitor", wintypes.HANDLE),
                ("szPhysicalMonitorDescription", wintypes.WCHAR * 128)]


MONITORENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                     ctypes.c_void_p, ctypes.POINTER(wintypes.RECT),
                                     ctypes.c_long)


def _monitors() -> list[PHYSICAL_MONITOR]:
    handles: list[ctypes.c_void_p] = []

    def enum(hmon, _hdc, _rect, _data):
        handles.append(ctypes.c_void_p(hmon))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(enum), 0)
    out: list[PHYSICAL_MONITOR] = []
    for hmon in handles:
        count = wintypes.DWORD(0)
        if not dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hmon, ctypes.byref(count)):
            continue
        if not count.value:
            continue
        arr = (PHYSICAL_MONITOR * count.value)()
        if dxva2.GetPhysicalMonitorsFromHMONITOR(hmon, count, arr):
            out.extend(arr)
    return out


def read_vcp(handle, code: int) -> tuple[int, int] | None:
    """Current + max value for a VCP code (the read API has a different name)."""
    cur = wintypes.DWORD(); mx = wintypes.DWORD()
    vcp_type = ctypes.c_ulong()
    ok = dxva2.GetVCPFeatureAndVCPFeatureReply(
        handle, ctypes.c_ubyte(code), ctypes.byref(vcp_type),
        ctypes.byref(cur), ctypes.byref(mx))
    return (cur.value, mx.value) if ok else None


def list_monitors() -> int:
    mons = _monitors()
    for i, m in enumerate(mons):
        lo, cur, hi = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
        bright = ""
        if dxva2.GetMonitorBrightness(m.hPhysicalMonitor,
                                      ctypes.byref(lo), ctypes.byref(cur), ctypes.byref(hi)):
            bright = f"brightness {cur.value}/{hi.value} (min {lo.value})"
        else:
            bright = "brightness: unsupported (DDC/CI off or not wired)"
        power = read_vcp(m.hPhysicalMonitor, VCP_POWER)
        if power:
            names = {1: "on", 2: "off(soft)", 3: "off(sleep)", 4: "standby", 5: "off"}
            bright += f" | power {power[0]} ({names.get(power[0], '?')})"
        print(f"[{i}] {m.szPhysicalMonitorDescription.strip():28} {bright}")
    if not mons:
        print("no physical monitors found")
    return len(mons)


def set_brightness(index: int, value: int) -> bool:
    mons = _monitors()
    if index >= len(mons):
        print(f"no monitor {index} (found {len(mons)})")
        return False
    m = mons[index]
    lo, cur, hi = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    if not dxva2.GetMonitorBrightness(m.hPhysicalMonitor,
                                      ctypes.byref(lo), ctypes.byref(cur), ctypes.byref(hi)):
        print("this monitor does not expose brightness via DDC/CI")
        return False
    clamped = max(int(lo.value), min(int(hi.value), int(value)))
    ok = bool(dxva2.SetMonitorBrightness(m.hPhysicalMonitor, wintypes.DWORD(clamped)))
    print(f"{'set' if ok else 'FAILED to set'} {m.szPhysicalMonitorDescription.strip()} "
          f"brightness -> {clamped} (was {cur.value})")
    return ok


def set_power(index: int, mode: str) -> bool:
    mons = _monitors()
    if index >= len(mons):
        print(f"no monitor {index} (found {len(mons)})")
        return False
    value = POWER_MODES[mode]
    ok = bool(dxva2.SetVCPFeature(mons[index].hPhysicalMonitor, VCP_POWER, wintypes.DWORD(value)))
    print(f"{'set' if ok else 'FAILED to set'} power mode -> {mode} ({value}) — "
          f"note: link stays up for standby on most panels, but 'off' can drop DP")
    return ok


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[1].lower()
    if cmd == "list":
        list_monitors()
        return 0
    if cmd == "brightness" and len(argv) == 4:
        return 0 if set_brightness(int(argv[2]), int(argv[3])) else 1
    if cmd == "step" and len(argv) == 4:
        # relative nudge, clamped: what a brightness hotkey needs
        mons = _monitors()
        idx = int(argv[2])
        if idx >= len(mons):
            print(f"no monitor {idx} (found {len(mons)})")
            return 1
        lo, cur, hi = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
        if not dxva2.GetMonitorBrightness(mons[idx].hPhysicalMonitor,
                                          ctypes.byref(lo), ctypes.byref(cur), ctypes.byref(hi)):
            print("brightness not exposed via DDC/CI")
            return 1
        return 0 if set_brightness(idx, cur.value + int(argv[3])) else 1
    if cmd == "power" and len(argv) == 4:
        if argv[3].lower() not in POWER_MODES:
            print(f"mode must be one of {', '.join(POWER_MODES)}")
            return 2
        return 0 if set_power(int(argv[2]), argv[3].lower()) else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
