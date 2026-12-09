"""Key-cap sprites must keep their *shape* at every canvas height.

The cluster is authored in px at the 1440 reference height. Cell rects and font
sizes were always scaled by ``overlay_scale_for``, but the CSS lengths (corner
radius, borders, cap inset, mouse dome) were fixed px — so at 960 (scale 2/3) a
12px radius covered 36% of a 33px cap against 23% at 1440, and the mouse dome's
32px radius dominated a body two-thirds the size. Reported 2026-12-06 when
capture moved from 1440p to a pro's own 1280x960: "the buttons' shape and sizes
are completely different".
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_SIBLING = Path("/data/Projects/CS2UtilArchive")
if not (_SIBLING / "scripts" / "render" / "overlay_assets.py").is_file():
    pytest.skip("CS2UtilArchive sibling checkout not present", allow_module_level=True)
sys.path.insert(0, str(_SIBLING))

from scripts.render.overlay_assets import _cluster_html  # noqa: E402
from scripts.render.overlay_layout import (  # noqa: E402
    overlay_scale_for,
    scaled_overlay_geom,
)

_SCALE = overlay_scale_for(960)


def _all_px(html: str, prop: str) -> list[float]:
    block = re.search(rf"{prop}:([^;\"}}]+)", html).group(1)
    return [float(v) for v in re.findall(r"(\d+(?:\.\d+)?)px", block)]


def _scaled(value: float) -> float:
    return round(value * _SCALE, 3)


def test_idle_radius_scales_with_the_canvas():
    assert _all_px(_cluster_html(1440, style="broadcast"), "border-radius")[0] == 12.0
    assert _all_px(_cluster_html(960, style="broadcast"), "border-radius")[0] == \
        pytest.approx(_scaled(12))


def test_mouse_dome_radii_scale_with_the_canvas():
    big = re.findall(r"border-radius:(\d+px \d+px \d+px \d+px)",
                     _cluster_html(1440, style="broadcast"))
    small = re.findall(r"border-radius:([\d.]+px [\d.]+px [\d.]+px [\d.]+px)",
                       _cluster_html(960, style="broadcast"))
    assert big and len(big) == len(small)
    for b, s in zip(big, small):
        bvals = [float(v[:-2]) for v in b.split()]
        svals = [float(v[:-2]) for v in s.split()]
        assert svals == [pytest.approx(_scaled(v), abs=0.01) for v in bvals]


def test_cap_inset_scales_with_the_canvas():
    assert _all_px(_cluster_html(960), "inset")[0] == pytest.approx(_scaled(2), abs=0.01)


def test_radius_is_a_constant_fraction_of_the_cap():
    """The invariant that actually matters: radius / cap height is constant."""
    def ratio(h):
        radius = float(re.search(r"border-radius:([\d.]+)px",
                                 _cluster_html(h)).group(1))
        inset = float(re.search(r"inset:([\d.]+)px", _cluster_html(h)).group(1))
        cap_h = scaled_overlay_geom(h)["w"][3] - 2 * inset
        return radius / cap_h

    assert ratio(960) == pytest.approx(ratio(1440), rel=0.03)
