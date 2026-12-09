"""Keep the machine awake for the duration of a render.

A POV render runs for hours unattended. If Windows sleeps (S0 low-power idle on
this laptop) or the session is suspended, CS2/HLAE stops presenting and the
capture dies mid-sequence — the same failure family as a covered or unfocused
game window. ``SetThreadExecutionState(ES_SYSTEM_REQUIRED | ES_CONTINUOUS)``
holds a power request for the life of the process.

It DOES set ``ES_AWAYMODE_REQUIRED``: that is precisely "the user is away, the
display may be off, but do NOT enter sleep". Without it the machine dropped into
Modern Standby mid-render (2026-11-13 23:04, S0ix for 7.5 h, render killed) even
though the AC monitor/standby timeouts were 0 — a display-off request from the
monitor keeper was read as "away", and nothing held a power request.

Deliberately does NOT set ``ES_DISPLAY_REQUIRED``: the screen may be off (or the
panel in DDC standby) without touching the render, and forcing the screen on
would fight the user.
"""
from __future__ import annotations

import ctypes
import os
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

_asserted = False


def assert_awake() -> bool:
    """Hold a system power request until the process exits. Idempotent."""
    global _asserted
    if _asserted:
        return True
    if os.name != "nt":
        # No Win32 power-request API on POSIX: nothing to hold, no-op success.
        return True
    try:
        result = ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)
        _asserted = bool(result)
        return _asserted
    except Exception:
        return False


WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
HWND_BROADCAST = 0xFFFF
_MONITOR_ON = -1
_MONITOR_OFF = 2


def display_off() -> bool:
    """Turn the GPU output off (DPMS) with the SYSTEM still awake.

    Do NOT use DDC standby (VCP 0xD6) for this: on the Philips Evnia it wedges
    the panel's DDC interface until a physical power cycle (measured
    2026-11-13). The Windows DPMS message darkens the same panel and is
    reversible from software.

    Safe only with an away-mode power request held (``assert_awake``): a
    display-off with no request reads as "user away" and the machine drops into
    Modern Standby, which is what killed a render on 2026-11-13.
    """
    if os.name != "nt":
        return True  # POSIX: no DPMS message bus; nothing to do.
    try:
        ctypes.windll.user32.SendMessageW(HWND_BROADCAST, WM_SYSCOMMAND,
                                          SC_MONITORPOWER, _MONITOR_OFF)
        return True
    except Exception:
        return False


def display_on() -> bool:
    """Wake the display (the inverse of ``display_off``)."""
    if os.name != "nt":
        return True  # POSIX: no DPMS message bus; nothing to do.
    try:
        ctypes.windll.user32.SendMessageW(HWND_BROADCAST, WM_SYSCOMMAND,
                                          SC_MONITORPOWER, _MONITOR_ON)
        return True
    except Exception:
        return False


class DisplayDarkener(threading.Thread):
    """Keep the screen dark for an unattended render, automatically.

    A render changes the display mode every time CS2 launches, and the panel
    switches itself back on for each new signal. Re-asserting DPMS on a timer is
    what makes "dark screen, rendering away" hands-off — no power button, and no
    DDC standby (which wedges this panel).
    """

    def __init__(self, *, interval: float = 15.0, verbose: bool = True):
        super().__init__(daemon=True)
        self.interval = max(5.0, float(interval))
        self.verbose = verbose
        self._stop_event = threading.Event()

    def run(self) -> None:
        assert_awake()          # system must stay up while the screen is off
        first = True
        while not self._stop_event.is_set():
            display_off()
            if first and self.verbose:
                print(f"  [screen] keeping the display off during the render "
                      f"(re-assert every {self.interval:.0f}s; away-mode holds the "
                      f"system awake)", flush=True)
                first = False
            if self._stop_event.wait(self.interval):
                break

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=10)
        display_on()


def release_awake() -> None:
    """Drop the power request (the process exiting does this anyway)."""
    global _asserted
    if not _asserted or os.name != "nt":
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass
    _asserted = False
