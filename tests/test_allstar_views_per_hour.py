"""views_per_hour must divide by the age at OBSERVATION, not at generation.

2026-11-13: the Nov-11 shortlist ranked Techno 2072/h above PR 694/h, and glm
leaned on that "3x the audience rate" to pick Techno. The numbers were an
artifact: views were read at ``observed_at`` but divided by the age at
generation time, so a clip observed 15.8h after publication was scored against
a 94.7h denominator. Recomputed at observation time PR is 4161/h and Techno
3820/h — the order flips.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from cs2archive.shorts import allstar_pool


def _row(clip_id: str, published: datetime, observed: datetime, views: int,
         match_id: str = "2400001") -> dict:
    return {
        "ok": True,
        "slug": "a-vs-b-iem-beijing-2026",
        "event_slug": "iem-beijing-2026",
        "match_id": match_id,
        "match_date": published.date().isoformat(),
        "clips": [{
            "clip_id": clip_id,
            "player": "tester",
            "steamid": "76561190000000001",
            "map": "de_mirage",
            "views": views,
            "published_at": published.isoformat(),
            "observed_at": observed.isoformat(),
            "title": "Mirage AK-47 4K",
            "kinds": ["4k"],
        }],
    }


def _pool(tmp_path, rows, now):
    probe = tmp_path / "probe.jsonl"
    probe.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    clips, _stats = allstar_pool.eligible_clips(
        days=7,
        out=probe,
        snapshots=tmp_path / "snaps.jsonl",
        db=tmp_path / "missing.sqlite3",
        now=now,
    )
    return {c["clip_id"]: c for c in clips}


def test_rate_uses_the_observation_time_not_generation_time(tmp_path):
    published = datetime(2026, 11, 7, 11, 40, tzinfo=timezone.utc)
    observed = published + timedelta(hours=15.8)
    now = published + timedelta(hours=94.7)
    clips = _pool(tmp_path, [_row("a", published, observed, 65744)], now)
    # 65744 / 15.8h, not 65744 / 94.7h
    assert clips["a"]["views_per_hour"] == round(65744 / 15.8, 2)


def test_stale_observation_does_not_penalise_a_clip(tmp_path):
    """Two clips with the same real rate must score the same, however stale."""
    published = datetime(2026, 11, 7, 11, 40, tzinfo=timezone.utc)
    now = published + timedelta(hours=100)
    fresh = _row("fresh", published, published + timedelta(hours=10), 10000,
                 match_id="2400001")
    stale = _row("stale", published, published + timedelta(hours=50), 50000,
                 match_id="2400002")
    clips = _pool(tmp_path, [fresh, stale], now)
    assert clips["fresh"]["views_per_hour"] == clips["stale"]["views_per_hour"] == 1000.0


def test_missing_observation_time_falls_back_to_no_rate(tmp_path):
    published = datetime(2026, 11, 7, 11, 40, tzinfo=timezone.utc)
    row = _row("a", published, published, 1000)
    row["clips"][0].pop("observed_at")
    clips = _pool(tmp_path, [row], published + timedelta(hours=10))
    assert clips["a"]["views_per_hour"] is None
