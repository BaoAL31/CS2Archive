"""Util-cam flight clips keep a fixed high-res source size.

The small PiP is produced by Lanczos-downscaling a full-resolution flight cam.
Deriving the source size from the delivered POV made 1280x960 POVs render
540x304 flight clips, visibly softer than the original pipeline's 1080p cams.
"""
from __future__ import annotations

import json
from pathlib import Path

from cs2archive.config import settings
from cs2archive.overlay import render_util_cams as ruc
from cs2archive.overlay import overlay_utilcams as u
from cs2archive.overlay._common import pip_capture_dimensions


def test_fixed_capture_size_is_1080p_by_default():
    assert pip_capture_dimensions() == (1920, 1080)
    assert ruc._pip_render_size(video_height=960) == (1920, 1080)
    assert ruc._pip_render_size(video_height=1440) == (1920, 1080)
    # Explicit override still works.
    assert ruc._pip_render_size(pip_width=826, pip_height=464) == (826, 464)


def test_capture_size_stamp_invalidates_low_res_cache(tmp_path, monkeypatch):
    root = tmp_path / "utility_cams"
    sub = root / "unnamed" / "spot"
    sub.mkdir(parents=True)
    low = sub / "flight_old.mp4"
    low.write_bytes(b"stale")
    seq = root / "_batch_workdir" / "demo" / "sequence-1-tick-1-to-2.mp4"
    seq.parent.mkdir(parents=True)
    seq.write_bytes(b"stale")

    monkeypatch.setattr(u, "_probe_video_size", lambda p: (540, 304))
    u._ensure_pip_capture_cache(root, 1920, 1080)

    assert not low.exists()
    assert not seq.exists()
    stamp = json.loads((root / u.PIP_CAPTURE_STAMP).read_text())
    assert stamp == {"version": 1, "width": 1920, "height": 1080}


def test_correct_size_cache_is_reused(tmp_path, monkeypatch):
    root = tmp_path / "utility_cams"
    sub = root / "unnamed" / "spot"
    sub.mkdir(parents=True)
    good = sub / "flight_ok.mp4"
    good.write_bytes(b"keep")
    monkeypatch.setattr(u, "_probe_video_size", lambda p: (1920, 1080))
    u._ensure_pip_capture_cache(root, 1920, 1080)
    assert good.exists()
    u._ensure_pip_capture_cache(root, 1920, 1080)
    assert good.exists()
