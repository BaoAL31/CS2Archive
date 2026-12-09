"""Linux streamed capture: CSDM's 'Raw files not found' is not fatal if video exists."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import cs2archive.pov.render_pov as rp

FFMPEG = "/usr/bin/ffmpeg"


def _make_mp4(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=s=64x64:d=0.2:r=30", "-c:v", "libx264", str(path)],
        capture_output=True,
    )
    assert r.returncode == 0, r.stderr.decode(errors="replace")


def test_raw_files_not_found_with_streamed_video_is_ok(tmp_path, capsys):
    out = tmp_path / "render"
    clip = out / "sequence-1-tick-1-to-2.mp4"
    _make_mp4(clip)
    # Make sure it clears the streamed-mezzanine floor.
    assert clip.stat().st_size < 1_048_576
    clip.write_bytes(clip.read_bytes() + b"\0" * (1_048_576 - clip.stat().st_size))

    result = rp._finish_csdm(
        ["csdm", "video", "--config-file", "x"], "trimmed rounds 11-11",
        None, 10.0, 1, "Raw files not found", output_dir=out)
    assert result == clip
    assert "WARN" in capsys.readouterr().out


def test_raw_files_not_found_without_video_still_fails(tmp_path):
    with pytest.raises(SystemExit):
        rp._finish_csdm(
            ["csdm", "video", "--config-file", "x"], "trimmed rounds 11-11",
            None, 10.0, 1, "Raw files not found", output_dir=tmp_path)
