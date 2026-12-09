"""Flight-clip rendering must not read trajectories.parquet itself.

``_render_throw_flight_clips`` used to load the whole parquet, group it by
``throw_id`` and copy every group into a dict it never read — a second full
read of a file ``split_straightforward`` had already loaded, purely to log a
count. The batched renderer subprocess loads trajectories on its own.
"""
from __future__ import annotations

from pathlib import Path


def test_flight_clips_do_not_read_trajectories_parquet(monkeypatch, tmp_path):
    import pandas as pd

    import cs2archive.overlay.lineup_select as lf
    import cs2archive.overlay.overlay_utilcams as ou

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "trajectories.parquet").write_bytes(b"not a real parquet")

    # is_renderable=False keeps the batch-render subprocess out of the test
    # while still exercising the trajectory block above it.
    throw = {
        "throw_id": "t1",
        "throw_tick": 2000,
        "util_type": "smoke",
        "round_num": 1,
        "is_renderable": False,
    }
    monkeypatch.setattr(ou, "_load_player_throws", lambda *a, **k: [throw])
    monkeypatch.setattr(ou, "_find_demo_data_dir", lambda _p: data_dir)
    monkeypatch.setattr(lf, "select_window_throws", lambda throws, ranges: throws)
    monkeypatch.setattr(lf, "split_straightforward", lambda throws, **k: (throws, []))
    monkeypatch.setattr(lf, "keep_first_per_util", lambda throws: throws)

    def boom(*_a, **_k):
        raise AssertionError("trajectories.parquet must not be read here")

    monkeypatch.setattr(pd, "read_parquet", boom)

    out = ou._render_throw_flight_clips(
        Path("x.dem"), "76561198041683378", 60.0, 100, tmp_path,
        round_offsets={1: 0.0}, round_tick_ranges={1: (1148, 5518)},
    )
    assert out == []


def test_missing_trajectories_still_warns(monkeypatch, tmp_path, capsys):
    """Dropping the load must not drop the diagnostic."""
    import cs2archive.overlay.lineup_select as lf
    import cs2archive.overlay.overlay_utilcams as ou

    data_dir = tmp_path / "data"
    data_dir.mkdir()  # no trajectories.parquet

    throw = {
        "throw_id": "t1",
        "throw_tick": 2000,
        "util_type": "smoke",
        "round_num": 1,
        "is_renderable": False,
    }
    monkeypatch.setattr(ou, "_load_player_throws", lambda *a, **k: [throw])
    monkeypatch.setattr(ou, "_find_demo_data_dir", lambda _p: data_dir)
    monkeypatch.setattr(lf, "select_window_throws", lambda throws, ranges: throws)
    monkeypatch.setattr(lf, "split_straightforward", lambda throws, **k: (throws, []))
    monkeypatch.setattr(lf, "keep_first_per_util", lambda throws: throws)

    ou._render_throw_flight_clips(
        Path("x.dem"), "76561198041683378", 60.0, 100, tmp_path,
        round_offsets={1: 0.0}, round_tick_ranges={1: (1148, 5518)},
    )
    assert "trajectories.parquet missing" in capsys.readouterr().out
