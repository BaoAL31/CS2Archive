"""Seams for the POV selector eval harness."""
from __future__ import annotations

from cs2archive.shorts.eval_pov_selector import (
    day_top1,
    format_report,
    leave_one_channel_out,
    load_rows,
    rating_of,
    video_spearman,
    within_fixture,
)


def _row(**over):
    base = {
        "video_id": "x", "channel": "LIM-CS POV | Pro Tournaments",
        "published_at": "2026-06-01T00:00:00+00:00", "age_days": 30,
        "target_views": 1000, "target_vpd": 33.0,
        "player": "frozen", "org": "FaZe", "map": "mirage",
        "opp": "PARIVISION", "opp_tier": "top20",
        "rating": 1.2, "rating_bucket": "1.2+",
        "kd": 1.5, "kd_bucket": "1.5+",
        "decider": "no", "won": "yes", "ot": "no",
        "derby_views": 5000, "stage": "other", "tier": "regular",
        "publish_weekday": "Monday", "multi": "unknown",
    }
    base.update(over)
    return base


def test_within_fixture_scores_a_perfect_predictor():
    rows = [
        _row(player="a", target_views=10_000),
        _row(player="b", target_views=1_000),
    ]
    block = within_fixture(rows, {"by_player": lambda r: r["player"] == "a"})
    assert block["by_player"]["fixtures"] == 1
    assert block["by_player"]["pairs"] == 1
    assert block["by_player"]["pairwise_acc"] == 1.0
    assert block["by_player"]["top1_acc"] == 1.0


def test_within_fixture_scores_an_inverted_predictor():
    rows = [
        _row(player="a", target_views=10_000),
        _row(player="b", target_views=1_000),
    ]
    block = within_fixture(rows, {"inverted": lambda r: r["player"] == "b"})
    assert block["inverted"]["pairwise_acc"] == 0.0
    assert block["inverted"]["top1_acc"] == 0.0


def test_within_fixture_needs_two_povs_per_fixture():
    rows = [_row(player="a", target_views=10_000)]
    block = within_fixture(rows, {"rating": rating_of})
    assert block["rating"]["fixtures"] == 0
    assert block["rating"]["pairwise_acc"] is None


def test_within_fixture_ignores_zero_view_rows():
    rows = [
        _row(player="a", target_views=0),
        _row(player="b", target_views=1_000),
    ]
    block = within_fixture(rows, {"rating": rating_of})
    assert block["rating"]["fixtures"] == 0


def test_day_top1_picks_the_best_fixture_of_the_day():
    rows = [
        _row(player="a", target_views=10_000, published_at="2026-06-01T00:00:00"),
        _row(player="b", target_views=1_000, published_at="2026-06-01T01:00:00"),
        _row(player="c", target_views=500, published_at="2026-06-01T02:00:00"),
    ]
    block = day_top1(rows, {"by_player": lambda r: r["player"] == "a"})
    assert block["by_player"]["days"] == 1
    assert block["by_player"]["top1_acc"] == 1.0


def test_day_top1_needs_three_rows():
    rows = [
        _row(player="a", target_views=10_000, published_at="2026-06-01T00:00:00"),
        _row(player="b", target_views=1_000, published_at="2026-06-01T01:00:00"),
    ]
    block = day_top1(rows, {"rating": rating_of})
    assert block["rating"]["days"] == 0
    assert block["rating"]["top1_acc"] is None


def test_video_spearman_tracks_the_target():
    rows = [
        _row(player="a", target_views=10_000, rating=2.0),
        _row(player="b", target_views=1_000, rating=1.0),
        _row(player="c", target_views=100, rating=0.5),
    ]
    block = video_spearman(rows, {"rating": rating_of})
    assert block["rating"] == 1.0


def test_leave_one_channel_out_skips_thin_channels():
    rows = [_row(channel="tiny", player="a"), _row(channel="tiny", player="b")]
    block = leave_one_channel_out(rows)
    assert block["tiny"]["skipped"] == "too few rows"


def test_leave_one_channel_out_grades_a_held_out_channel():
    rows = []
    for channel in ("big", "held"):
        for i in range(30):
            rows.append(_row(
                channel=channel, player=f"p{i}", target_views=1000 + i * 100,
                published_at=f"2026-06-{i % 28 + 1:02d}T00:00:00",
            ))
    block = leave_one_channel_out(rows)
    assert block["held"]["rows"] == 30
    assert "model_pairwise" in block["held"]
    assert "rating_pairwise" in block["held"]


def test_format_report_renders_every_block():
    rows = [
        _row(player="a", target_views=10_000),
        _row(player="b", target_views=1_000),
    ]
    from cs2archive.shorts.eval_pov_selector import evaluate
    text = format_report(evaluate(rows))
    assert "within-fixture" in text
    assert "day top-1" in text
    assert "leave-one-channel-out" in text


def test_load_rows_reads_jsonl(tmp_path):
    path = tmp_path / "rows.jsonl"
    path.write_text('{"player": "a"}\n{"player": "b"}\n', encoding="utf-8")
    assert [r["player"] for r in load_rows(path)] == ["a", "b"]
