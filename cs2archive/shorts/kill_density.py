"""Kill density: how tightly a clip's kills are packed.

This is the one measurement that decides whether a multikill reads as a single
burst or as several unrelated cleanups. It lives in its own module so the hook
scorer (``cs2archive/pov/build_hook_timeline.py``) and the Shorts picker
(``cs2archive/shorts/picker_nominations.py``) cannot drift apart: a 29-second
hole between two kills is dead air in both products, and a clip carrying one
must never outrank a tight burst on kill count alone.

The failure this prevents, measured 2026-11-13: zorte's Ancient "ACE" is five
kills spread over 45.2s with a 29.1s hole in the middle; PR's Mirage 4K is four
USP headshots inside 3.5s. Ranked on the label and the kill count the ace wins,
which is wrong — the ace is five separate cleanups, the 4K is one reaction
burst. ``seconds_per_kill`` puts them at 11.3s and 1.16s.
"""

from __future__ import annotations

# Gaps at or below this are normal spacing inside a burst; anything above it is
# dead time the viewer sits through.
DEAD_AIR_GRACE_S = 3.0


def dead_air_seconds(gaps: list[float]) -> float:
    """Seconds of the clip that are dead time: every gap beyond the grace."""
    return round(sum(max(0.0, float(g) - DEAD_AIR_GRACE_S) for g in gaps), 2)


def seconds_per_kill(span_seconds: float, kills: int) -> float | None:
    """Mean seconds between consecutive kills. ``None`` for a single kill."""
    if kills < 2:
        return None
    return round(float(span_seconds) / (kills - 1), 2)


def max_gap_seconds(gaps: list[float]) -> float | None:
    """The longest single hole between two kills, or ``None`` if there is one."""
    return round(max(float(g) for g in gaps), 2) if gaps else None
