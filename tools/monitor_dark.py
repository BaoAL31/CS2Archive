"""Keep the panel dark while a render runs.

A single DDC standby does not survive a render: every CS2 launch sets a new
display mode (e.g. 2304x1440), the monitor sees fresh signal and switches itself
back on. This re-asserts the request on a timer instead — safe for the render,
because the DISPLAY LINK stays up (verified: desktop stays 2560x1440, CS2 keeps
capturing with the panel in standby), unlike cutting power to the monitor, which
can drop DP and renegotiate the desktop mid-render.

Usage:
    python tools/monitor_dark.py --mode standby --interval 15     # run until Ctrl-C
    python tools/monitor_dark.py --mode standby --minutes 120     # bounded
    python tools/monitor_dark.py --on                             # restore
"""
from __future__ import annotations

import argparse
import ctypes
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import monitor_ddc as ddc  # noqa: E402

SC_MONITORPOWER = 0xF170
WM_SYSCOMMAND = 0x0112


def windows_display_off() -> bool:
    """Ask Windows to power the display down (DPMS), which also darkens the panel."""
    HWND_BROADCAST = 0xFFFF
    ok = ctypes.windll.user32.SendMessageW(HWND_BROADCAST, WM_SYSCOMMAND,
                                           SC_MONITORPOWER, 2)
    return bool(ok)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("standby", "off"), default="standby",
                    help="DDC power mode: standby (4) or off (5). Default standby.")
    ap.add_argument("--interval", type=float, default=15.0,
                    help="Seconds between re-assertions (default 15).")
    ap.add_argument("--minutes", type=float, default=0.0,
                    help="Stop after N minutes (0 = until interrupted).")
    ap.add_argument("--index", type=int, default=0, help="Monitor index (default 0).")
    ap.add_argument("--dpms", action="store_true",
                    help="ALSO send the Windows display-off message. Off by "
                         "default: Windows reads a display-off request as 'user "
                         "away', and without a power request it entered Modern "
                         "Standby mid-render (2026-11-13).")
    ap.add_argument("--on", action="store_true", help="Restore the monitor and exit.")
    args = ap.parse_args(argv[1:])

    if args.on:
        ddc.set_power(args.index, "on")
        return 0

    deadline = time.time() + args.minutes * 60 if args.minutes > 0 else None
    sent = 0
    try:
        while True:
            ddc.set_power(args.index, args.mode)
            if args.dpms:
                windows_display_off()
            sent += 1
            if sent == 1:
                print(f"[dark] asserting {args.mode} every {args.interval:.0f}s "
                      f"(Ctrl-C to stop; restore with --on)", flush=True)
            if deadline and time.time() >= deadline:
                print(f"[dark] {sent} assertions, time limit reached", flush=True)
                break
            time.sleep(max(2.0, args.interval))
    except KeyboardInterrupt:
        print(f"\n[dark] stopped after {sent} assertions", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
