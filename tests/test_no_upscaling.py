"""No implicit upscaling: the master keeps the capture resolution.

The game already applies the player's stretch, so the pipeline captures at the
aspect-correct machine maximum and delivers that. ``--width/--height`` still
resizes on request (opt-in), and ``--defer-scale`` survives only as a no-op
alias for the old flag.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cs2archive.config import settings
from cs2archive.pov.pipeline import Pipeline

FFMPEG = settings.ffmpeg_exe
FFPROBE = settings.ffprobe_exe
NATIVE = (960, 540)
TARGET = (1920, 1080)
DURATION = 5


def _make_batch(folder: Path, size: tuple[int, int] = NATIVE) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    clip = folder / "batch-001-001.mp4"
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc2=size={size[0]}x{size[1]}:rate=30:d={DURATION}",
         "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={DURATION}",
         "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest", str(clip)],
        capture_output=True, check=True, timeout=120,
    )
    return clip


def _resolution(path: Path) -> tuple[int, int]:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    w, h = r.stdout.strip().split(",")[:2]
    return int(w), int(h)


def _run_concat(folder: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "cs2archive.pov.concat_rounds", str(folder), *extra],
        capture_output=True, text=True, timeout=600,
    )


def test_concat_keeps_the_master_at_the_capture_resolution(tmp_path):
    folder = tmp_path / "renders"
    _make_batch(folder)
    r = _run_concat(folder)
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-800:]
    assert _resolution(folder / "combined.mp4") == NATIVE


def test_defer_scale_is_a_noop_alias(tmp_path):
    """The old flag must not resurrect a scale pass."""
    folder = tmp_path / "renders"
    _make_batch(folder)
    r = _run_concat(folder, "--defer-scale")
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-800:]
    assert "no-op" in r.stdout
    assert _resolution(folder / "combined.mp4") == NATIVE


def test_explicit_width_height_still_resizes(tmp_path):
    """Opt-in resize keeps working — it is just never implicit."""
    folder = tmp_path / "renders"
    _make_batch(folder)
    r = _run_concat(folder, "--width", str(TARGET[0]), "--height", str(TARGET[1]))
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-800:]
    assert _resolution(folder / "combined.mp4") == TARGET


def test_resize_survives_the_resume_path(tmp_path):
    folder = tmp_path / "renders"
    _make_batch(folder)
    args = ("--width", str(TARGET[0]), "--height", str(TARGET[1]))
    assert _run_concat(folder, *args).returncode == 0
    # Second run: combined.mp4 exists, no clips left -> resume branch.
    r = _run_concat(folder, *args)
    assert r.returncode == 0, r.stdout[-800:]
    assert _resolution(folder / "combined.mp4") == TARGET


# ── pipeline wiring ─────────────────────────────────────────────────────

DELIVERY = (2560, 1440)


def _pipeline(tmp_path: Path, *, skip_overlay: bool, **argkw) -> Pipeline:
    p = Pipeline.__new__(Pipeline)
    p.skip_overlay = skip_overlay
    p.render_dir = tmp_path / "renders"
    p.render_dir.mkdir(parents=True, exist_ok=True)
    p.youtube_dir = tmp_path / "youtube"
    base = {"width": None, "height": None}
    base.update(argkw)
    p.args = SimpleNamespace(**base)
    p.meta = {}
    p.state = {"data": {}}
    return p


def _make_combined(path: Path, size: tuple[int, int]) -> Path:
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc2=size={size[0]}x{size[1]}:rate=30:d={DURATION}",
         "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", str(path)],
        capture_output=True, check=True, timeout=120,
    )
    return path


def _patch_concat(p, monkeypatch, size=NATIVE) -> list[list[str]]:
    seen: list[list[str]] = []

    def fake_run_py(args, **_kw):
        seen.append(list(args))
        _make_combined(p.render_dir / "combined.mp4", size)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(p, "_run_py", fake_run_py)
    monkeypatch.setattr(p, "_check_voice_capture", lambda _s: None)
    monkeypatch.setattr(p, "_validate_concat", lambda *_a, **_k: None)
    monkeypatch.setattr(p, "_copy_video_to_youtube", lambda *_a, **_k: None)
    monkeypatch.setattr(p, "_copy_round_offsets", lambda *_a, **_k: None)
    return seen


def test_step_concat_keeps_the_overlay_master_native(tmp_path, monkeypatch):
    """The overlay encode owns the delivery canvas, so concat does not touch it."""
    p = _pipeline(tmp_path, skip_overlay=False)
    _make_batch(p.render_dir)
    seen = _patch_concat(p, monkeypatch)

    p.step_concat()
    assert "--width" not in seen[0]
    assert "--height" not in seen[0]
    assert "--defer-scale" not in seen[0]


def test_step_concat_delivers_the_canvas_for_raw_only(tmp_path, monkeypatch):
    """--raw-only has no overlay encode, so concat carries the 2560x1440 canvas."""
    p = _pipeline(tmp_path, skip_overlay=True)
    _make_batch(p.render_dir)
    seen = _patch_concat(p, monkeypatch, size=DELIVERY)

    p.step_concat()
    assert seen[0][seen[0].index("--width") + 1] == str(DELIVERY[0])
    assert seen[0][seen[0].index("--height") + 1] == str(DELIVERY[1])


def test_step_concat_ignores_the_capture_size_override_for_the_overlay_path(
        tmp_path, monkeypatch):
    """--width/--height are a capture override; they do not resize the master."""
    p = _pipeline(tmp_path, skip_overlay=False, width=TARGET[0], height=TARGET[1])
    _make_batch(p.render_dir)
    seen = _patch_concat(p, monkeypatch)

    p.step_concat()
    assert "--width" not in seen[0]
    assert "--height" not in seen[0]


def test_overlay_target_size_is_the_delivery_canvas(tmp_path):
    """A capture-resolution master is always stretched to 2560x1440."""
    p = _pipeline(tmp_path, skip_overlay=False)
    native = _make_combined(p.render_dir / "combined.mp4", NATIVE)
    assert p._overlay_target_size(native) == DELIVERY


def test_overlay_target_size_ignores_the_capture_size_override(tmp_path):
    p = _pipeline(tmp_path, skip_overlay=False, width=TARGET[0], height=TARGET[1])
    native = _make_combined(p.render_dir / "combined.mp4", NATIVE)
    assert p._overlay_target_size(native) == DELIVERY


def test_overlay_target_size_is_none_when_the_size_already_matches(tmp_path):
    p = _pipeline(tmp_path, skip_overlay=False)
    scaled = _make_combined(p.render_dir / "combined.mp4", DELIVERY)
    assert p._overlay_target_size(scaled) is None


def test_overlay_target_size_is_none_when_the_probe_fails(tmp_path):
    p = _pipeline(tmp_path, skip_overlay=False)
    assert p._overlay_target_size(tmp_path / "missing.mp4") is None


@pytest.mark.parametrize("size", [(1280, 960), (1024, 768), (1440, 1080),
                                  (1920, 1080), (1350, 1080)])
def test_every_capture_aspect_and_size_is_stretched_to_the_canvas(tmp_path, size):
    p = _pipeline(tmp_path, skip_overlay=False)
    src = _make_combined(p.render_dir / "combined.mp4", size)
    assert p._overlay_target_size(src) == DELIVERY
