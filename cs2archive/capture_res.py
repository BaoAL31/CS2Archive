"""Capture-resolution policy for POV / hook / intro renders.

Policy (2026-12): **capture the POV's aspect ratio at the highest resolution
this machine can render** (``capture_size_for_aspect``): the pro's aspect
(4:3, 16:9, ...) drives the framing and the pixel count is the machine
maximum, capped at the 2560x1440 export target. The pro's recorded
resolution is used only as an aspect source when ``aspect_ratio`` is
missing.

At a fixed aspect every resolution shows the same view, FOV and model
proportions; the differences are sampling density and sharpness. The
crosshair was the open question (post-1.41.8 CVars are pixel values), so it
was A/B'd against pro-res footage of the same round: CS2 scales it with the
backbuffer (thickness 3 / span 7 at 1440p vs 2 / 4 at 960p), so the capture
policy does not change its apparent size.

The desktop ceiling still matters: CS2/HLAE cannot render a backbuffer taller
than the desktop (``crosshair_code.effective_crosshair_height`` enforces the
same bound for crosshair pixel conversion). Measured 2026-10: requesting
``1920x1440`` on a 1920x1080 desktop produced a **1920x1080** clip — the height
is clamped but the requested width kept, silently changing the aspect ratio.
``fit_within_machine`` scales the pair together instead.

There is no capture-side stretch to be had: ``startmovie`` dumps the render
backbuffer, so capture size == the resolution CS2 renders at, and the
stretch (4:3 -> 16:9) is applied once in the delivery encode.
"""

from __future__ import annotations

import os

# Fallback caps, used ONLY when the desktop cannot be measured. The real caps
# are the desktop itself, clamped to the 2560x1440 export target: capturing the
# export size natively means concat has nothing to upscale (no resample, no
# softness, and a much cheaper step), while capturing BEYOND it would only be
# downscaled again — wasted GPU time.
CAPTURE_MAX_HEIGHT = 1080
CAPTURE_MAX_WIDTH = 1920

# Upload/export target (concat_rounds FINAL). Capture never exceeds it.
EXPORT_MAX_HEIGHT = 1440
EXPORT_MAX_WIDTH = 2560

# THE delivery canvas. Every long-form POV ships at exactly this size, whatever
# CS2 rendered: a 4:3 pro's 1280x960 master is stretched to fill 16:9 once, in
# the overlay's own encode (no second pass). Capture is deliberately NOT this
# size — see capture_size_for_player.
DELIVERY_SIZE: tuple[int, int] = (EXPORT_MAX_WIDTH, EXPORT_MAX_HEIGHT)


def delivery_size() -> tuple[int, int]:
    """Canvas every POV is delivered on: 2560x1440, aspect ignored.

    Separate from the capture size on purpose. Capture follows the POV's
    aspect ratio at this machine's maximum (``capture_size_for_player``); the
    delivered frame is stretched to this canvas regardless, so capturing
    beyond it would only be downscaled again.
    """
    return DELIVERY_SIZE

# Fallback when the POV has no aspect ratio on record.
DEFAULT_ASPECT = "16:9"

_ASPECTS: dict[str, float] = {
    "4:3": 4 / 3,
    "5:4": 5 / 4,
    "16:9": 16 / 9,
    "16:10": 16 / 10,
    "21:9": 21 / 9,
    "32:9": 32 / 9,
}


def _posix_desktop_size() -> tuple[int, int] | None:
    """Best-effort POSIX desktop size: explicit env vars, then X11 tools.

    An explicit override wins (useful for headless/SSH rendering where no X
    display is reachable). ``xrandr``/``xdpyinfo`` are consulted only when
    present; absence of a display is normal on Linux and simply falls back to
    the conservative caps below. Windows never calls this.
    """
    # Settings loaded from .env are only exported to os.environ once; make sure
    # that has happened before reading the override.
    from cs2archive.config import apply_runtime_env
    apply_runtime_env()

    try:
        w = int(os.environ.get("CS2ARCHIVE_DESKTOP_WIDTH", ""))
        h = int(os.environ.get("CS2ARCHIVE_DESKTOP_HEIGHT", ""))
        if w >= 800 and h >= 600:
            return w, h
    except (TypeError, ValueError):
        pass

    import re
    import shutil
    import subprocess

    for cmd in (["xrandr", "--current"], ["xdpyinfo"]):
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            out = subprocess.run([exe, *cmd[1:]], capture_output=True,
                                 text=True, timeout=5).stdout
        except Exception:
            continue
        m = re.search(r"\b(\d{3,5})\s*x\s*(\d{3,5})\b", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None


def desktop_height() -> int:
    """Desktop height in physical pixels (HLAE's backbuffer ceiling)."""
    if os.name == "nt":
        try:
            import ctypes

            h = int(ctypes.windll.user32.GetSystemMetrics(1))  # SM_CYSCREEN
            if h >= 600:
                return h
        except Exception:
            pass
    else:
        # No GetSystemMetrics on Linux: use an env override or X11 probe.
        size = _posix_desktop_size()
        if size and size[1] >= 600:
            return size[1]
    return CAPTURE_MAX_HEIGHT


def desktop_width() -> int:
    """Desktop width in physical pixels (bound on the derived capture width)."""
    if os.name == "nt":
        try:
            import ctypes

            w = int(ctypes.windll.user32.GetSystemMetrics(0))  # SM_CXSCREEN
            if w >= 800:
                return w
        except Exception:
            pass
    else:
        size = _posix_desktop_size()
        if size and size[0] >= 800:
            return size[0]
    return CAPTURE_MAX_WIDTH


def parse_aspect(text: str) -> float | None:
    """Parse "4:3" / "16:9" / "16:10" / "1024x768" into a width/height ratio."""
    s = (text or "").strip().lower()
    if not s:
        return None
    if ":" in s:
        a, _, b = s.partition(":")
        if a in _ASPECTS and b in _ASPECTS:
            return _ASPECTS[a] / _ASPECTS[b]
        try:
            aw, ah = float(a), float(b)
        except ValueError:
            return None
        return aw / ah if aw > 0 and ah > 0 else None
    if "x" in s:
        a, _, b = s.partition("x")
        try:
            aw, ah = int(a), int(b)
        except ValueError:
            return None
        return aw / ah if aw > 0 and ah > 0 else None
    return _ASPECTS.get(s)


def capture_size_for_aspect(
    aspect: str | float | None,
    *,
    max_height: int | None = None,
    max_width: int | None = None,
) -> tuple[int, int]:
    """Highest even WxH for ``aspect`` that this machine can render.

    Height is the smaller of ``max_height`` (default: desktop height) and the
    export height (1440); width follows. If the derived width busts ``max_width``
    (default: desktop width, capped at the export width) the pair is scaled down
    together so the ratio is preserved. On a 1440p display a 16:9 POV captures
    at the 2560x1440 export size, so concat has nothing to upscale.
    """
    if isinstance(aspect, (int, float)):
        ar = float(aspect)
    else:
        ar = parse_aspect(aspect or "") or parse_aspect(DEFAULT_ASPECT)  # type: ignore[assignment]
    if not ar or ar <= 0:
        ar = parse_aspect(DEFAULT_ASPECT)  # type: ignore[assignment]

    # Height is the binding constraint: above the desktop HLAE clamps it and
    # keeps the requested width, silently changing the aspect ratio. The ceiling
    # is the SMALLER of the desktop and the export target, so a 1440p display
    # captures 1440p natively (concat then skips the upscale entirely) and a
    # 1080p display keeps today's behaviour.
    limit_h = min(int(max_height or desktop_height()), EXPORT_MAX_HEIGHT)
    h = limit_h if limit_h >= 600 else CAPTURE_MAX_HEIGHT
    w = int(round(h * ar))

    limit_w = min(int(max_width or desktop_width()), EXPORT_MAX_WIDTH)
    if w > limit_w:
        w = limit_w
        h = int(round(w / ar))

    # HUD/crosshair layouts want even dimensions.
    w -= w % 2
    h -= h % 2
    return w, h


def capture_size_for_steam_id(steam_id: str) -> tuple[int, int] | None:
    """Capture WxH for a Recognised-Pro steam_id, or None when unknown."""
    try:
        import json
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / ".data" / "player_accounts.json"
        accounts = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    acct = next(
        (a for a in accounts if str(a.get("steam_id")) == str(steam_id)), None
    )
    return capture_size_for_player(acct)


def _recorded_resolution(account: dict) -> tuple[int, int] | None:
    """The pro's own in-game resolution from a player_accounts record.

    ``resolution`` ("1280x960") is the prosettings value; ``capture_width`` /
    ``capture_height`` are its parsed twin and cover older records. Since the
    2026-12 policy change this is only an **aspect source** for
    ``capture_size_for_player``, not the capture size itself.
    """
    text = str(account.get("resolution") or "").strip().lower()
    if "x" in text:
        a, _, b = text.partition("x")
        try:
            w, h = int(a), int(b)
        except ValueError:
            w = h = 0
        if w >= 640 and h >= 480:
            return w, h
    try:
        w = int(account.get("capture_width") or 0)
        h = int(account.get("capture_height") or 0)
    except (TypeError, ValueError):
        return None
    if w >= 640 and h >= 480:
        return w, h
    return None


def fit_within_machine(w: int, h: int) -> tuple[int, int]:
    """Scale ``w x h`` down (never up) to fit this desktop and the export cap.

    A resolution larger than the desktop is unusable: the engine clamps the
    height but keeps the width, silently changing the aspect ratio. Scaling the
    pair together keeps the framing; even dimensions keep HUD/crosshair
    layouts on whole pixels.
    """
    w, h = int(w), int(h)
    limit_w = max(640, min(desktop_width(), EXPORT_MAX_WIDTH))
    limit_h = max(480, min(desktop_height(), EXPORT_MAX_HEIGHT))
    scale = min(1.0, limit_w / w, limit_h / h)
    if scale < 1.0:
        w, h = int(round(w * scale)), int(round(h * scale))
    w -= w % 2
    h -= h % 2
    return w, h


def capture_size_for_player(account: dict | None) -> tuple[int, int] | None:
    """Capture WxH for a player_accounts.json record, or None if unknown.

    **The aspect ratio at the machine maximum is the capture size** (2026-12).
    At a fixed aspect the view, FOV and model proportions are identical at
    every resolution, so the pro's own resolution adds no framing information
    the aspect does not already carry; it only capped the pixel count at what
    they happened to play at (e.g. 1280x960). The machine maximum keeps the
    detail the delivery encode can use instead of starting from a small master
    and upscaling.

    The recorded resolution is still read when ``aspect_ratio`` is missing
    (and ``capture_width``/``capture_height`` cover older records): it is the
    only way to recover the aspect for those entries.

    The frame is fitted inside the desktop and the export cap by
    ``capture_size_for_aspect`` (aspect preserved, never upscaled past the
    export target).
    """
    if not account:
        return None
    aspect = str(account.get("aspect_ratio") or "")
    if parse_aspect(aspect):
        return capture_size_for_aspect(aspect)
    recorded = _recorded_resolution(account)
    if recorded:
        return capture_size_for_aspect(recorded[0] / recorded[1])
    return None
