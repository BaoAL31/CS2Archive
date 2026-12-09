"""Capture-resolution policy (2026-12).

**The POV's aspect ratio at this machine's maximum is the capture size**:
Jorko's 1280x960 4:3 renders at the highest even 4:3 the machine can do
(1440x1080 on a 1080p desktop, 1920x1440 on a 1440p one), not at 1280x960.
The pro's recorded resolution is only an aspect source when ``aspect_ratio``
is missing. Never above the desktop height or the 2560x1440 export cap —
measured 2026-10: requesting a backbuffer taller than the desktop makes the
engine clamp the height but keep the width, silently changing the aspect
ratio.

The crosshair is the one HUD element whose apparent size can follow the
backbuffer (post-1.41.8 CVars are pixel values), so a max-res capture is
compared against pro-res footage of the same round before its conversion is
trusted.
"""
from __future__ import annotations

import pytest

from cs2archive import capture_res


@pytest.fixture(autouse=True)
def _pin_desktop(monkeypatch: pytest.MonkeyPatch):
    """Pin the desktop so the goldens do not depend on the test machine."""
    monkeypatch.setattr(capture_res, "desktop_height", lambda: 1080)
    monkeypatch.setattr(capture_res, "desktop_width", lambda: 1920)


@pytest.mark.parametrize(
    ("aspect", "expected"),
    [
        ("4:3", (1440, 1080)),
        ("16:9", (1920, 1080)),
        ("16:10", (1728, 1080)),
        ("5:4", (1350, 1080)),
        # Wider than the desktop: width is the binding bound, ratio preserved.
        ("21:9", (1920, 822)),
    ],
)
def test_machine_max_per_aspect(aspect: str, expected: tuple[int, int]):
    assert capture_res.capture_size_for_aspect(aspect) == expected


def test_prosettings_resolution_does_not_cap_the_capture_size():
    """TeSeS plays 1024x768 4:3; the 4:3 machine maximum is what gets rendered."""
    acct = {"resolution": "1024x768", "aspect_ratio": "4:3",
            "capture_width": 1024, "capture_height": 768}
    assert capture_res.capture_size_for_player(acct) == (1440, 1080)


def test_jorko_captures_4_3_at_the_machine_maximum():
    acct = {"resolution": "1280x960", "aspect_ratio": "4:3",
            "scaling_mode": "Stretched", "capture_width": 1280,
            "capture_height": 960}
    assert capture_res.capture_size_for_player(acct) == (1440, 1080)


def test_resolution_string_is_only_an_aspect_source():
    acct = {"resolution": "1280x960"}
    assert capture_res.capture_size_for_player(acct) == (1440, 1080)


def test_capture_width_height_are_an_aspect_source_too():
    acct = {"capture_width": 1440, "capture_height": 1080}
    assert capture_res.capture_size_for_player(acct) == (1440, 1080)


def test_a_4k_record_on_1080p_stays_at_the_export_aspect_maximum():
    """4K 16:9 on a 1080p desktop: aspect preserved, capped by the desktop."""
    acct = {"resolution": "3840x2160", "aspect_ratio": "16:9"}
    assert capture_res.capture_size_for_player(acct) == (1920, 1080)


def test_a_4k_resolution_on_a_1440p_desktop_stops_at_the_export_cap(monkeypatch):
    monkeypatch.setattr(capture_res, "desktop_height", lambda: 1440)
    monkeypatch.setattr(capture_res, "desktop_width", lambda: 2560)
    acct = {"resolution": "3840x2160", "aspect_ratio": "16:9"}
    assert capture_res.capture_size_for_player(acct) == (2560, 1440)


def test_no_recorded_resolution_falls_back_to_the_aspect_maximum():
    acct = {"aspect_ratio": "4:3"}
    assert capture_res.capture_size_for_player(acct) == (1440, 1080)


def test_unknown_player_returns_none_then_caller_falls_back_to_16_9():
    assert capture_res.capture_size_for_player(None) is None
    assert capture_res.capture_size_for_player({}) is None
    w, h = capture_res.capture_size_for_aspect("", max_height=1080, max_width=1920)
    assert (w, h) == (1920, 1080)


def test_height_never_exceeds_the_desktop_or_the_export():
    """Above the desktop HLAE clamps height and keeps width -> aspect changes.

    The ceiling is min(desktop, 1440 export), so a 1080p desktop still caps at
    1080 and a 1440p one captures 1440 (asserted against the passed desktop,
    not a hardcoded machine constant).
    """
    for desktop_h, desktop_w in ((1080, 1920), (1440, 2560), (2160, 3840)):
        w, h = capture_res.capture_size_for_aspect("4:3", max_height=desktop_h,
                                                   max_width=desktop_w)
        assert h <= min(desktop_h, 1440)
        assert abs((w / h) - (4 / 3)) < 0.02


def test_dimensions_are_even():
    for aspect in ("4:3", "16:9", "16:10", "5:4", "21:9", "32:9"):
        w, h = capture_res.capture_size_for_aspect(aspect)
        assert w % 2 == 0 and h % 2 == 0, aspect


def test_1440p_desktop_captures_the_export_size_natively():
    """A 1440p display must capture 2560x1440 (16:9) so nothing is upscaled."""
    from cs2archive.capture_res import capture_size_for_aspect

    assert capture_size_for_aspect("16:9", max_height=1440, max_width=2560) == (2560, 1440)
    # 4:3 keeps its aspect at full height, so only the stretch remains
    assert capture_size_for_aspect("4:3", max_height=1440, max_width=2560) == (1920, 1440)


def test_1080p_desktop_behaviour_is_unchanged():
    from cs2archive.capture_res import capture_size_for_aspect

    assert capture_size_for_aspect("16:9", max_height=1080, max_width=1920) == (1920, 1080)
    assert capture_size_for_aspect("4:3", max_height=1080, max_width=1920) == (1440, 1080)


def test_capture_never_exceeds_the_export_target():
    from cs2archive.capture_res import capture_size_for_aspect

    # a 4K desktop must not capture 4K — that would only be downscaled again
    assert capture_size_for_aspect("16:9", max_height=2160, max_width=3840) == (2560, 1440)
