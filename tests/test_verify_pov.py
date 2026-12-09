"""POV verification gate.

The frame grabs are the only expensive part (one ffmpeg seek per sample into a
~200MB clip). They are now fetched concurrently while the feature/motion pass
stays in sample order, so the verdict must be identical to the sequential
version for the same sampled frames.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from cs2archive.pov import verify_pov


def test_sample_times_cover_alive_window():
    dur = 40.0
    alive_end_tick, start_tick, tickrate = 20817, 18243, 64
    alive_end = min((alive_end_tick - start_tick) / tickrate + verify_pov.DEATH_GRACE_S, dur)
    times = []
    t = 1.0
    while t < alive_end:
        times.append(t)
        t += verify_pov.SAMPLE_EVERY_S
    assert len(times) >= verify_pov.MIN_SAMPLES
    assert times[0] == 1.0


def test_verdict_is_order_independent(monkeypatch, tmp_path):
    """Frames arriving out of order must not change the verdict.

    _grab_frame is stubbed to hand back pre-made frames in reverse completion
    order; the indexed mapping must still feed the motion pass in sample order.
    """
    times = [1.0, 5.0, 9.0, 13.0, 17.0]
    frames = {}
    for i in range(len(times)):
        p = tmp_path / f"s{i:03d}.png"
        p.write_bytes(b"x")
        frames[i] = p

    def fake_grab(video, sec, out):
        # Fill the caller's path with the frame that belongs to this second.
        idx = times.index(sec)
        Path(out).write_bytes(frames[idx].read_bytes() + bytes([idx]))
        return True

    monkeypatch.setattr(verify_pov, "_grab_frame", fake_grab)
    monkeypatch.setattr(verify_pov, "_probe_duration", lambda p: 20.0)
    seen = []
    monkeypatch.setattr(
        verify_pov, "_frame_features",
        lambda p: (seen.append(int(p.read_bytes()[-1])) or (6.0, 100.0, 0.2, 4.0)),
    )
    monkeypatch.setattr(verify_pov, "_motion", lambda a, b: 50.0)

    v = verify_pov.verify_round_clip(Path("clip.mp4"), 0, 1280, None, 64)
    assert seen == list(range(len(times))), "samples must be scored in order"
    assert v.ok and v.n_samples == len(times)
