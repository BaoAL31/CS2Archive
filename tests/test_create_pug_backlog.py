"""Seams for the FACEIT pug backlog creator (roster + performance gate)."""
from __future__ import annotations

from datetime import datetime

from cs2archive.faceit.create_pug_backlog import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_MIN_KILLS,
    DEFAULT_MIN_LEVEL,
    DEFAULT_MIN_RATING,
    DEFAULT_ROSTER,
    PugCandidate,
    _map_display,
    _num,
    _player_level,
    _stat_line,
    gate_reason,
    rank,
    select,
    too_old,
)


def _cand(**over) -> PugCandidate:
    base = dict(
        player="donk", faceit_nick="donk666", player_id="pid-1",
        match_id="1-abc", map="Mirage", kills=25, deaths=14,
        rating=1.60, score="13 / 7",
        played_at=datetime(2026, 11, 13, 12, 0, 0),
    )
    base.update(over)
    return PugCandidate(**base)


def test_gate_passes_a_clean_game():
    assert gate_reason(_cand()) == ""


def test_gate_rejects_low_kills():
    reason = gate_reason(_cand(kills=12))
    assert reason.startswith("kills 12 <")
    assert str(DEFAULT_MIN_KILLS) in reason


def test_gate_rejects_negative_kd_even_with_many_kills():
    # 26-27 is the shape of the two negatives the competitor channels shipped.
    reason = gate_reason(_cand(kills=26, deaths=27))
    assert "not positive" in reason


def test_gate_rejects_even_kd():
    assert "not positive" in gate_reason(_cand(kills=26, deaths=26))


def test_gate_accepts_zero_deaths():
    assert gate_reason(_cand(kills=26, deaths=0)) == ""


def test_gate_rejects_low_rating():
    reason = gate_reason(_cand(rating=1.05))
    assert reason.startswith("rating 1.05 <")
    assert str(DEFAULT_MIN_RATING) in reason


def test_rating_floor_sits_where_their_publish_rate_turns():
    # publish rate is 11% at 1.1-1.2 and 23% at 1.2-1.3, so the floor is 1.20
    assert DEFAULT_MIN_RATING == 1.20
    assert gate_reason(_cand(rating=1.15)) != ""
    assert gate_reason(_cand(rating=1.25)) == ""


def test_gate_thresholds_are_overridable():
    assert gate_reason(_cand(kills=10, deaths=5), min_kills=10) == ""
    assert gate_reason(_cand(rating=1.0), min_rating=1.0) == ""


def test_rank_prefers_more_kills():
    # kills is a positive term; hold deaths and rating fixed to isolate it
    quiet = _cand(player="quiet", kills=26, deaths=15, rating=1.30)
    loud = _cand(player="loud", kills=34, deaths=15, rating=1.30)
    assert [x.player for x in rank([quiet, loud])] == ["loud", "quiet"]


def test_rank_prefers_lower_deaths():
    # deaths is NEGATIVE in the fitted pattern (-0.491): they prefer stomps
    clean = _cand(player="clean", kills=30, deaths=8, rating=1.60)
    messy = _cand(player="messy", kills=30, deaths=28, rating=1.60)
    assert [x.player for x in rank([messy, clean])] == ["clean", "messy"]


def test_rank_prefers_higher_rating():
    # rating is the strongest term (+0.746)
    hi = _cand(player="hi", kills=30, deaths=15, rating=2.10)
    lo = _cand(player="lo", kills=30, deaths=15, rating=1.30)
    assert [x.player for x in rank([lo, hi])] == ["hi", "lo"]


def test_rank_does_not_order_by_rounds_alone():
    # rounds is a weak term (+0.112); a long low-rating game must not win
    long_ = _cand(player="long", kills=30, deaths=25, rating=1.25, score="19 / 16")
    short = _cand(player="short", kills=30, deaths=12, rating=1.90, score="13 / 5")
    assert rank([long_, short])[0].player == "short"


def test_involvement_and_rounds():
    c = _cand(kills=25, deaths=14, score="13 / 11")
    assert c.involvement == 39
    assert c.rounds == 24


def test_too_old_matches_the_measured_faceit_retention():
    # 25 and 29 days old still had a Watch Demo button; 76 and 79 did not
    now = datetime(2026, 11, 15, 12, 0, 0)
    assert DEFAULT_MAX_AGE_DAYS == 30
    assert not too_old(_cand(played_at=datetime(2026, 10, 17)), now=now)   # 29d
    assert not too_old(_cand(played_at=datetime(2026, 10, 21)), now=now)   # 25d
    assert too_old(_cand(played_at=datetime(2026, 8, 30)), now=now)        # 77d
    assert too_old(_cand(played_at=datetime(2026, 8, 28)), now=now)        # 79d


def test_too_old_keeps_undated_candidates():
    # an unknown age is not evidence of expiry
    assert not too_old(_cand(played_at=None), now=datetime(2026, 11, 15))


def test_too_old_can_be_disabled():
    old = _cand(played_at=datetime(2020, 1, 1))
    assert too_old(old, max_age_days=0, now=datetime(2026, 11, 15)) is False


def test_min_level_guards_against_wrong_accounts():
    # every roster player is a tier-1 pro, so a sub-Level-10 resolution is a
    # wrong account (kyousuke -> Level 1, s1mple -> Level 3, Senzu -> Level 4)
    assert DEFAULT_MIN_LEVEL == 10


def test_player_level_reads_the_cs2_skill_level():
    class _C:
        def __init__(self, payload):
            self.payload = payload

        async def get_player(self, _pid):
            return self.payload

    import asyncio

    ok = _C({"games": {"cs2": {"skill_level": "10"}}})
    assert asyncio.run(_player_level(ok, "pid")) == 10
    low = _C({"games": {"cs2": {"skill_level": "4"}}})
    assert asyncio.run(_player_level(low, "pid")) == 4
    assert asyncio.run(_player_level(_C(None), "pid")) is None
    assert asyncio.run(_player_level(_C({"games": {}}), "pid")) is None


def test_stat_line_matches_by_player_id_not_nick():
    stats = {"players": {
        "donk666": {"player_id": "pid-1", "kills": "25"},
        "someone": {"player_id": "pid-2", "kills": "9"},
    }}
    line = _stat_line(stats, "pid-1")
    assert line is not None and line["kills"] == "25"
    assert _stat_line(stats, "pid-missing") is None


def test_num_handles_faceit_strings():
    assert _num("21") == 21.0
    assert _num("1.62") == 1.62
    assert _num("?") == 0.0
    assert _num(None) == 0.0
    assert _num("?", default=-1.0) == -1.0


def test_map_display_strips_prefix_and_capitalises():
    assert _map_display("de_mirage") == "Mirage"
    assert _map_display("nuke") == "Nuke"
    assert _map_display("cache") == "Cache"
    assert _map_display("") == "Unknown"


def test_kd_property_handles_zero_deaths():
    assert _cand(kills=20, deaths=0).kd == 20.0
    assert round(_cand(kills=20, deaths=10).kd, 2) == 2.0


def test_default_roster_is_the_observed_star_list():
    assert "donk" in DEFAULT_ROSTER
    assert "ZywOo" in DEFAULT_ROSTER
    assert len(DEFAULT_ROSTER) == len(set(DEFAULT_ROSTER))


def test_select_takes_one_game_per_player():
    games = [
        _cand(player="donk", kills=26, deaths=22),
        _cand(player="donk", kills=38, deaths=12),
        _cand(player="ZywOo", kills=30, deaths=18),
    ]
    picked = select(games, limit=0, roster_order=("donk", "ZywOo"))
    assert [c.player for c in picked] == ["donk", "ZywOo"]
    # donk's higher-kill game wins, not his quieter one
    assert picked[0].kills == 38


def test_select_orders_by_roster_not_by_game_quality():
    # ZywOo's game is longer, but donk is earlier in the roster
    games = [
        _cand(player="ZywOo", deaths=25),
        _cand(player="donk", deaths=12),
    ]
    picked = select(games, limit=0, roster_order=("donk", "ZywOo"))
    assert [c.player for c in picked] == ["donk", "ZywOo"]


def test_select_respects_limit():
    games = [_cand(player=p, deaths=20) for p in ("donk", "ZywOo", "s1mple")]
    picked = select(games, limit=2, roster_order=("donk", "ZywOo", "s1mple"))
    assert [c.player for c in picked] == ["donk", "ZywOo"]


def test_select_puts_unlisted_players_last():
    games = [_cand(player="unknown"), _cand(player="donk")]
    picked = select(games, limit=0, roster_order=("donk",))
    assert [c.player for c in picked] == ["donk", "unknown"]


def test_write_pug_card_lands_in_the_date_priority_folder(tmp_path, monkeypatch):
    import json

    from cs2archive.faceit import create_pug_backlog as mod

    monkeypatch.setattr(mod, "BACKLOG_DIR", tmp_path)
    card = mod.write_pug_card(
        _cand(player="donk", kills=32, deaths=22, rating=1.42),
        demo_path=tmp_path / "donk-Ancient-2026-11-13.dem",
    )
    assert card.exists()
    assert card.parent == tmp_path / "faceit" / "2026-11-13" / "mid"
    meta = json.loads(card.read_text(encoding="utf-8"))
    assert meta["pug"] is True
    assert meta["is_faceit"] is True
    assert meta["player"] == "donk"
    assert meta["map"] == "Mirage"
    assert meta["kills"] == 32
    assert meta["deaths"] == 22
    assert meta["kd"] == "32-22"
    assert meta["pug_rating"] == 1.42
    assert meta["faceit_match_id"] == "1-abc"
    assert meta["match_date"] == "2026-11-13"
    assert "pipeline_cmd" in meta
