"""A clip that probes as 0s must stop the concat, never be appended silently.

2026-11-08: the wicadia render was killed mid-write, leaving a truncated
round-024 clip. ffprobe reported 0 duration; concat printed
"[warn] ffprobe returned 0 duration" and carried on, so the run claimed
"24 rounds concat'd" while round 24 contributed 0.0s — a whole round of the POV
was missing, and only the overlay noticed (two util throws in that round).
"""
from pathlib import Path

from cs2archive.pov.concat_rounds import _probe_durations_strict


def test_zero_duration_clip_is_fatal(tmp_path: Path):
    import pytest

    good = tmp_path / "round-001-tick-1-to-100.mp4"
    bad = tmp_path / "round-002-tick-200-to-300.mp4"
    good.write_bytes(b"x")
    bad.write_bytes(b"x")

    def probe(p):
        return 12.5 if p.name.startswith("round-001") else 0.0

    with pytest.raises(SystemExit):
        _probe_durations_strict([good, bad], probe=probe)


def test_all_positive_durations_pass_through(tmp_path: Path):
    a = tmp_path / "round-001-tick-1-to-100.mp4"
    b = tmp_path / "round-002-tick-200-to-300.mp4"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    out = _probe_durations_strict([a, b], probe=lambda p: 10.0)
    assert out == [10.0, 10.0]
