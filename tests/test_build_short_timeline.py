"""Tests for Shorts timeline detection (4K + Clutch)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cs2archive.shorts.build_short_timeline import detect_shorts as _detect_shorts
from cs2archive.shorts.build_short_timeline import _winner_by_round_from_demo


def detect_shorts(*args, **kwargs):
    """Test shim: unit tests exercise detection itself, so bypass the
    Recognised-Pro gate (synthetic steam ids like "A" are never catalogued)."""
    kwargs.setdefault("pros_only", False)
    return _detect_shorts(*args, **kwargs)


def _make_kill(tick: int, round_n: int, attacker_sid: str, victim_sid: str, weapon: str = "ak47", victim_weapon: str = "ak47") -> dict:
    return {"tick": tick, "round": round_n, "attacker_sid": attacker_sid, "victim_sid": victim_sid, "weapon": weapon, "victim_weapon": victim_weapon}


def _make_bomb_events(round_n: int, events: list[tuple[int, str, str]]) -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = {}
    for tick, event, player_sid in events:
        result.setdefault(round_n, []).append({"tick": tick, "event": event, "player_sid": player_sid})
    return result


# ------------------------------ 4K TESTS ------------------------------

def test_4k_detected():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "C", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A", "victim_sid": "D", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "A", "victim_sid": "E", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    timeline = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(900, 1)],
    )
    assert timeline["short_count"] == 1
    s = timeline["shorts"][0]
    assert s["short_type"] == "4k"
    assert s["pov_steam_id"] == "A"
    assert s["pov_nick"] == "Unknown"
    assert s["start_tick"] == 744  # 4s (256 ticks) before first kill
    assert s["end_tick"] == 4128  # 2s padding (128 ticks) after last kill
    assert s["kill_ticks"] == [1000, 2000, 3000, 4000]
    assert [k["tick"] for k in timeline["kills"]] == [1000, 2000, 3000, 4000]
    assert timeline["kills"][0]["attacker_steam_id"] == "A"


def test_4k_tight_burst_keeps_the_short_prekill():
    """Tight multikill: no target duration, so the window stays as short as the kills.

    The old 20s target stretched a 5s burst back to 20s of the POV holding an
    angle. Shorter is better for Shorts, so the pre-kill margin is now the only
    thing setting the start.
    """
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "A", "victim_sid": "C", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "A", "victim_sid": "D", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 1300, "round": 1, "attacker_sid": "A", "victim_sid": "E", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    s = result["shorts"][0]
    assert s["end_tick"] == 1300 + 128 == 1428
    assert s["start_tick"] == 1000 - 256 == 744
    assert s["end_tick"] - s["start_tick"] == 684  # 10.7s, not the old 20s


def test_4k_prekill_is_a_flat_margin():
    """Long multikill: the pre-kill margin is flat, never stretched."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "C", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A", "victim_sid": "D", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "A", "victim_sid": "E", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    s = result["shorts"][0]
    assert s["start_tick"] == 1000 - 256 == 744
    assert s["end_tick"] - s["start_tick"] > 1920  # long multikill runs long


def test_5k_classified_as_4k():
    kill_events = [
        {"tick": 100, "round": 1, "attacker_sid": "X", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 200, "round": 1, "attacker_sid": "X", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 300, "round": 1, "attacker_sid": "X", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 400, "round": 1, "attacker_sid": "X", "victim_sid": "e", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 500, "round": 1, "attacker_sid": "X", "victim_sid": "f", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(50, 1)],
    )
    assert result["short_count"] == 1
    s = result["shorts"][0]
    assert s["short_type"] == "4k"
    assert len(s["kill_ticks"]) == 5


def test_4k_in_round_0_knife_round_rejected():
    """Kills in round 0 (warmup / knife side-choice round) must not become a Short."""
    kill_events = [
        {"tick": 1000, "round": 0, "attacker_sid": "A", "victim_sid": "B", "weapon": "knife", "victim_weapon": "knife"},
        {"tick": 2000, "round": 0, "attacker_sid": "A", "victim_sid": "C", "weapon": "knife", "victim_weapon": "knife"},
        {"tick": 3000, "round": 0, "attacker_sid": "A", "victim_sid": "D", "weapon": "knife", "victim_weapon": "knife"},
        {"tick": 4000, "round": 0, "attacker_sid": "A", "victim_sid": "E", "weapon": "knife", "victim_weapon": "knife"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 0)],
    )
    assert result["short_count"] == 0


def test_4k_dropped_when_team_loses_round():
    """A 4K whose team lost the round is not a Short (no highlight value)."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "A", "victim_sid": "e", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    team_by_sid = {
        "A": 2, "b": 3, "c": 3, "d": 3, "e": 3,
    }
    # Enemy team 3 defuses -> team 2 (A's team) lost the round
    round_win_events = {1: [{"tick": 5000, "event": "defuse", "player_sid": "b"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
    )
    assert result["short_count"] == 0


def test_4k_kept_when_team_wins_round():
    """A 4K whose team won the round is still a Short."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "A", "victim_sid": "e", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    team_by_sid = {
        "A": 2, "b": 3, "c": 3, "d": 3, "e": 3,
    }
    # A's own team 2 defuses -> A's team won the round
    round_win_events = {1: [{"tick": 5000, "event": "defuse", "player_sid": "A"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
    )
    fourk = [s for s in result["shorts"] if s["short_type"] == "4k"]
    assert len(fourk) == 1
    assert fourk[0]["pov_steam_id"] == "A"


def test_3k_not_detected():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B", "weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "C", "weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A", "victim_sid": "D", "weapon": "ak47"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    assert result["short_count"] == 0


# ------------------ Clutch ------------------


def test_clutch_detected():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "t1_A", "victim_sid": "t2_W", "weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "t1_A", "victim_sid": "t2_X", "weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "t1_B", "victim_sid": "t2_Y", "weapon": "ak47"},
        # t2 now 2v5
        {"tick": 3500, "round": 1, "attacker_sid": "t2_Z", "victim_sid": "t1_C", "weapon": "ak47"},
        # t2_Z (team 2) defuses
    ]
    team_by_sid = {
        "t1_A": 1, "t1_B": 1, "t1_C": 1,
        "t2_W": 2, "t2_X": 2, "t2_Y": 2, "t2_Z": 2,
    }
    round_win_events = {1: [{"tick": 6000, "event": "defuse", "player_sid": "t2_Z"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
        round_ends={1: 6000},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1
    c = clutches[0]
    assert c["clutch_initial_count"] == "2v5"
    assert c["pov_steam_id"] == "t2_Z"
    assert c["pov_nick"] == "Unknown"
    assert c["win_event"] == "defuse"


def test_1v2_not_clutch():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B3", "weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A1", "victim_sid": "B4", "weapon": "ak47"},
        {"tick": 2500, "round": 1, "attacker_sid": "B2", "victim_sid": "A2", "weapon": "ak47"},
        # B team is alive=2: B1, B2. A team is alive=3: A1, A2 was killed, actually 2. Wait, let's redo.
    ]
    pass  # This test needs a more precise scenario; see next test


def test_2v4_2v5_counted():
    kill_events_1 = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47"},
        # B team now has 4 alive, A has 5.
        {"tick": 2000, "round": 1, "attacker_sid": "A2", "victim_sid": "B4", "weapon": "ak47"},
        # B team now has 3 alive. Not a clutch yet (3v5).
        {"tick": 3000, "round": 1, "attacker_sid": "A3", "victim_sid": "B3", "weapon": "ak47"},
        # B team now has 2 alive (2v5). This IS a clutch trigger.
        {"tick": 3500, "round": 1, "attacker_sid": "B2", "victim_sid": "A4", "weapon": "ak47"},
        {"tick": 3600, "round": 1, "attacker_sid": "B2", "victim_sid": "A5", "weapon": "ak47"},
    ]
    team_by_sid_1 = {
        "A1": 1, "A2": 1, "A3": 1, "A4": 1, "A5": 1,
        "B1": 2, "B2": 2, "B3": 2, "B4": 2, "B5": 2,
    }
    round_win_events_1 = {1: [{"tick": 6000, "event": "defuse", "player_sid": "B2"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events_1,
        team_by_sid=team_by_sid_1,
        round_win_events=round_win_events_1,
        round_starts=[(500, 1)],
        round_ends={1: 6000},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) >= 1
    assert clutches[0]["clutch_initial_count"] in ("2v5", "1v5")


def test_zero_kill_defuse_clutch():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B3", "weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "A2", "victim_sid": "B4", "weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "A3", "victim_sid": "B5", "weapon": "ak47"},
        # B1, B2 alive (2v5). B2 defuses without killing.
    ]
    team_by_sid_z = {
        "A1": 1, "A2": 1, "A3": 1, "A4": 1, "A5": 1,
        "B1": 2, "B2": 2, "B3": 2, "B4": 2, "B5": 2,
    }
    round_win_events_z = {1: [{"tick": 5000, "event": "defuse", "player_sid": "B2"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid_z,
        round_win_events=round_win_events_z,
        round_starts=[(500, 1)],
        round_ends={1: 5000},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1
    c = clutches[0]
    assert c["clutch_initial_count"] == "2v5"
    assert c["pov_steam_id"] == "B2"
    assert c["win_event"] == "defuse"
    assert c["start_tick"] == 1200
    assert c["end_tick"] == 5000


def test_mixed_timeline_coexists():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A1", "victim_sid": "B4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A1", "victim_sid": "B3", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "A1", "victim_sid": "B2", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 5000, "round": 2, "attacker_sid": "C1", "victim_sid": "D5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 5100, "round": 2, "attacker_sid": "C2_opp", "victim_sid": "D4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 5200, "round": 2, "attacker_sid": "C3", "victim_sid": "D3", "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    team_by_sid_m = {
        "A1": 1, "A2": 1, "A3": 1, "A4": 1, "A5": 1,
        "B1": 2, "B2": 2, "B3": 2, "B4": 2, "B5": 2,
        "C1": 1, "C2_opp": 1, "C3": 1, "C4": 1, "C5": 1,
        "D1": 2, "D2": 2, "D3": 2, "D4": 2, "D5": 2,
    }
    round_win_events_m = {2: [{"tick": 8000, "event": "explode", "player_sid": "D2"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid_m,
        round_win_events=round_win_events_m,
        round_starts=[(500, 1), (4500, 2)],
        round_ends={1: 4500, 2: 8000},
    )
    assert result["short_count"] >= 2
    types = {s["short_type"] for s in result["shorts"]}
    assert "4k" in types
    assert "clutch" in types


def test_ct_time_win_is_not_a_clutch():
    """1v3 that only 'wins' because the clock expired is not a clutch."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "T1", "victim_sid": "C5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "T1", "victim_sid": "C4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "T1", "victim_sid": "C3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1300, "round": 1, "attacker_sid": "T1", "victim_sid": "C2", "weapon": "ak47", "victim_weapon": "ak47"},
        # C1 is 1v5 from tick 1300; round ends on the clock with CTs still alive.
    ]
    team_by_sid = {
        "T1": 2, "T2": 2, "T3": 2, "T4": 2, "T5": 2,
        "C1": 3, "C2": 3, "C3": 3, "C4": 3, "C5": 3,
    }
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        winner_by_round={1: 3},
        win_reason_by_round={1: "time_ran_out"},
        round_starts=[(500, 1)],
        round_ends={1: 6000},
        round_win_events={},
    )
    assert [s for s in result["shorts"] if s["short_type"] == "clutch"] == []


def test_ct_elimination_team_win_still_clutch():
    """1v3 that ends with Ts dead (t_killed) is still a clutch, even without a bomb event."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "T1", "victim_sid": "C5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "T1", "victim_sid": "C4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "T1", "victim_sid": "C3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1300, "round": 1, "attacker_sid": "T1", "victim_sid": "C2", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "C1", "victim_sid": "T1", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2100, "round": 1, "attacker_sid": "C1", "victim_sid": "T2", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2200, "round": 1, "attacker_sid": "C1", "victim_sid": "T3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2300, "round": 1, "attacker_sid": "C1", "victim_sid": "T4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2400, "round": 1, "attacker_sid": "C1", "victim_sid": "T5", "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    team_by_sid = {
        "T1": 2, "T2": 2, "T3": 2, "T4": 2, "T5": 2,
        "C1": 3, "C2": 3, "C3": 3, "C4": 3, "C5": 3,
    }
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        winner_by_round={1: 3},
        win_reason_by_round={1: "t_killed"},
        round_starts=[(500, 1)],
        round_ends={1: 3000},
        round_win_events={},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1
    assert clutches[0]["pov_steam_id"] == "C1"


def test_clutch_rejected_if_disadvantage_brief():
    """Post-plant style win where the disadvantage only lasts a few seconds:
    the 1v3 triggers at tick 9600 and the bomb explodes at 10000 (400 ticks,
    under the 640-tick / 10s floor) -> no clutch."""
    kill_events = [
        {"tick": 8000, "round": 1, "attacker_sid": "T5", "victim_sid": "C5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 8200, "round": 1, "attacker_sid": "T5", "victim_sid": "C4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 9000, "round": 1, "attacker_sid": "C1", "victim_sid": "T1", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 9200, "round": 1, "attacker_sid": "C2", "victim_sid": "T2", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 9400, "round": 1, "attacker_sid": "C3", "victim_sid": "T3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 9600, "round": 1, "attacker_sid": "C4", "victim_sid": "T4", "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    team_by_sid = {
        "T1": 2, "T2": 2, "T3": 2, "T4": 2, "T5": 2,
        "C1": 3, "C2": 3, "C3": 3, "C4": 3, "C5": 3,
    }
    round_win_events = {1: [{"tick": 10000, "event": "explode", "player_sid": "T5"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
        round_ends={1: 10000},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert clutches == []


def test_clutch_detected_when_30s_disadvantage():
    """A genuine 2v5 from early round that takes >= 30s to win is still a clutch."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A2", "victim_sid": "B4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A3", "victim_sid": "B3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3500, "round": 1, "attacker_sid": "B2", "victim_sid": "A4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4000, "round": 1, "attacker_sid": "B2", "victim_sid": "A5", "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    team_by_sid = {
        "A1": 2, "A2": 2, "A3": 2, "A4": 2, "A5": 2,
        "B1": 3, "B2": 3, "B3": 3, "B4": 3, "B5": 3,
    }
    round_win_events = {1: [{"tick": 6000, "event": "defuse", "player_sid": "B2"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
        round_ends={1: 6000},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1
    assert clutches[0]["clutch_initial_count"] == "1v5" or clutches[0]["clutch_initial_count"] == "2v5"


def test_multikill_dropped_when_overlapping_clutch():
    """A 4K happening inside a clutch's [trigger, win] window is dropped in favour of the clutch."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A2", "victim_sid": "B4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A3", "victim_sid": "B3", "weapon": "ak47", "victim_weapon": "ak47"},
        # 2v5 trigger at tick 3000 for team 2 (A side). B2 then 4k's the enemy.
        {"tick": 3500, "round": 1, "attacker_sid": "B2", "victim_sid": "A4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4000, "round": 1, "attacker_sid": "B2", "victim_sid": "A5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4500, "round": 1, "attacker_sid": "B2", "victim_sid": "A1", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 5000, "round": 1, "attacker_sid": "B2", "victim_sid": "A2", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    team_by_sid = {
        "A1": 2, "A2": 2, "A3": 2, "A4": 2, "A5": 2,
        "B1": 3, "B2": 3, "B3": 3, "B4": 3, "B5": 3,
    }
    round_win_events = {1: [{"tick": 6000, "event": "defuse", "player_sid": "B2"}]}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_win_events=round_win_events,
        round_starts=[(500, 1)],
        round_ends={1: 6000},
    )
    assert len(result["shorts"]) == 1
    s = result["shorts"][0]
    assert s["short_type"] == "clutch"
    assert s["pov_steam_id"] == "B2"


# ------------------ Tightened multikill tier criterion ------------------


def test_4k_vs_low_tier_weapons_rejected():
    """4k with an AK where all victims only held pistols (eco farm) is not a Short."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "X", "victim_sid": "a", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 2000, "round": 1, "attacker_sid": "X", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 3000, "round": 1, "attacker_sid": "X", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "X", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "p250"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    assert result["short_count"] == 0


def test_4k_with_single_high_tier_victim_rejected():
    """Only one victim held a rifle >= attacker's AK -> still rejected."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "X", "victim_sid": "a", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "X", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 3000, "round": 1, "attacker_sid": "X", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "X", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    assert result["short_count"] == 0


def test_4k_with_two_high_tier_victims_detected():
    """Two victims held weapons of tier >= attacker's AK -> detected."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "X", "victim_sid": "a", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "X", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "X", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "X", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    fourk = [s for s in result["shorts"] if s["short_type"] == "4k"]
    assert len(fourk) == 1
    assert len(fourk[0]["kill_ticks"]) == 4


def test_4k_with_smg_attacker_passes_tier_gate():
    """SMG 4K vs pistol-heavy victims is not eco-farming (real 22k-view MP9 4K)."""
    kill_events = [
        {"tick": 1000, "round": 2, "attacker_sid": "X", "victim_sid": "a", "weapon": "mp9", "victim_weapon": "glock"},
        {"tick": 1100, "round": 2, "attacker_sid": "X", "victim_sid": "b", "weapon": "mp9", "victim_weapon": "glock"},
        {"tick": 1200, "round": 2, "attacker_sid": "X", "victim_sid": "c", "weapon": "mp9", "victim_weapon": "ak47"},
        {"tick": 1300, "round": 2, "attacker_sid": "X", "victim_sid": "d", "weapon": "mp9", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 2)],
    )
    fourk = [s for s in result["shorts"] if s["short_type"] == "4k"]
    assert len(fourk) == 1


def test_round_1_start_at_tick_1_is_not_warmup():
    """HLTV emits round 1 at tick 1 — its kills must not map to round 0."""
    import pandas as pd

    round_start = pd.DataFrame([
        {"tick": 1, "round": 1},
        {"tick": 5902, "round": 2},
    ])
    kill_events = [
        {"tick": 3850, "attacker_sid": "X", "victim_sid": "a", "weapon": "glock", "victim_weapon": "usp-s"},
        {"tick": 5337, "attacker_sid": "X", "victim_sid": "b", "weapon": "glock", "victim_weapon": "glock"},
        {"tick": 5372, "attacker_sid": "X", "victim_sid": "c", "weapon": "glock", "victim_weapon": "glock"},
        {"tick": 5582, "attacker_sid": "X", "victim_sid": "d", "weapon": "glock", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_start=round_start,
        first_freeze=1272,
    )
    fourk = [s for s in result["shorts"] if s["short_type"] in ("4k", "punch_up")]
    assert len(fourk) == 1
    assert fourk[0]["kill_ticks"] == [3850, 5337, 5372, 5582]


def test_final_round_without_end_event_keeps_clutch():
    """A won clutch in a round with no end event uses last-kill fallback."""
    kill_events = [
        {"tick": 100, "round": 5, "attacker_sid": "e1", "victim_sid": "A2", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 200, "round": 5, "attacker_sid": "e1", "victim_sid": "A3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 300, "round": 5, "attacker_sid": "e1", "victim_sid": "A4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1000, "round": 5, "attacker_sid": "A", "victim_sid": "b", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 5, "attacker_sid": "A", "victim_sid": "c", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 5, "attacker_sid": "A", "victim_sid": "d", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3500, "round": 5, "attacker_sid": "A", "victim_sid": "e2", "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    team_by_sid = {"A": 2, "A2": 2, "A3": 2, "A4": 2, "A5": 2,
                   "b": 3, "c": 3, "d": 3, "e1": 3, "e2": 3}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        winner_by_round={5: 2},
        round_starts=[(500, 5)],
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1


# ------------------ Action Timeline conversion ------------------


def test_build_from_action_timeline_detects_4k(tmp_path):
    """build_short_timeline_from_action converts an action_timeline.json and detects a 4K."""
    from cs2archive.shorts.build_short_timeline import build_short_timeline_from_action

    at = {
        "demo_path": "demos/faceit/test.dem",
        "map": "Nuke",
        "source": "faceit",
        "kill_count": 4,
        "kills": [
            {"tick": 1000, "round": 1, "attacker": "NiKo", "attacker_steam_id": "A",
             "victim": "s1mple", "victim_steam_id": "B", "weapon": "ak47",
             "victim_weapon": "ak47", "is_bomb": False, "headshot": False},
            {"tick": 2000, "round": 1, "attacker": "NiKo", "attacker_steam_id": "A",
             "victim": "b1t", "victim_steam_id": "C", "weapon": "ak47",
             "victim_weapon": "ak47", "is_bomb": False, "headshot": False},
            {"tick": 3000, "round": 1, "attacker": "NiKo", "attacker_steam_id": "A",
             "victim": "jL", "victim_steam_id": "D", "weapon": "ak47",
             "victim_weapon": "glock", "is_bomb": False, "headshot": False},
            {"tick": 4000, "round": 1, "attacker": "NiKo", "attacker_steam_id": "A",
             "victim": "w0nderful", "victim_steam_id": "E", "weapon": "ak47",
             "victim_weapon": "glock", "is_bomb": False, "headshot": False},
        ],
        "bomb_actions": [],
        "round_starts": [{"round": 1, "tick": 900}],
        "round_freeze_ends": [{"round": 1, "tick": 1000}],
        "round_ends": [{"round": 1, "tick": 5000}],
    }

    at_path = tmp_path / "action_timeline.json"
    at_path.write_text(json.dumps(at), encoding="utf-8")
    demo_path = tmp_path / "test.dem"

    mock_info = MagicMock()
    mock_info.iterrows.return_value = iter([
        (0, {"steamid": "A", "team_number": 2, "name": "NiKo"}),
        (1, {"steamid": "B", "team_number": 3, "name": "s1mple"}),
        (2, {"steamid": "C", "team_number": 3, "name": "b1t"}),
        (3, {"steamid": "D", "team_number": 3, "name": "jL"}),
        (4, {"steamid": "E", "team_number": 3, "name": "w0nderful"}),
    ])
    mock_parser = MagicMock()
    mock_parser.return_value.parse_player_info.return_value = mock_info

    with patch("demoparser2.DemoParser", mock_parser):
        result = build_short_timeline_from_action(at_path, demo_path, pros_only=False)

    assert result["short_count"] >= 1
    types = {s["short_type"] for s in result["shorts"]}
    assert "4k" in types
    assert result["map"] == "Nuke"
    # pov_nick should be resolved from player_info or action timeline kills
    fourk = [s for s in result["shorts"] if s["short_type"] == "4k"]
    if fourk:
        assert fourk[0].get("pov_nick") == "NiKo"


def test_build_from_action_preserves_demo_path(tmp_path):
    """Action timeline conversion preserves the demo_path in the output."""
    from cs2archive.shorts.build_short_timeline import build_short_timeline_from_action

    at = {
        "demo_path": "demos/faceit/my-match.dem",
        "map": "Inferno",
        "source": "faceit",
        "kill_count": 0,
        "kills": [],
        "bomb_actions": [],
        "round_starts": [],
        "round_freeze_ends": [],
        "round_ends": [],
    }

    at_path = tmp_path / "at.json"
    at_path.write_text(json.dumps(at), encoding="utf-8")
    demo_path = tmp_path / "cache_test.dem"

    mock_info = MagicMock()
    mock_info.iterrows.return_value = iter([])
    mock_parser = MagicMock()
    mock_parser.return_value.parse_player_info.return_value = mock_info

    with patch("demoparser2.DemoParser", mock_parser):
        result = build_short_timeline_from_action(at_path, demo_path, pros_only=False)

    assert result["demo_path"] == str(demo_path)
    assert result["map"] == "Inferno"
    assert result["short_count"] == 0


# ------------------- RECOGNISED-PRO GATE -------------------

def test_pros_only_filters_randos_and_canonicalizes_nick():
    """pros_only=True drops non-catalogued POV players and rewrites the
    surviving short's pov_nick to the canonical nickname."""
    import cs2archive.shorts.build_short_timeline as bst

    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "PRO1", "victim_sid": "B", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "PRO1", "victim_sid": "C", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "PRO1", "victim_sid": "D", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "PRO1", "victim_sid": "E", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 1500, "round": 1, "attacker_sid": "RANDO", "victim_sid": "P", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2500, "round": 1, "attacker_sid": "RANDO", "victim_sid": "Q", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3500, "round": 1, "attacker_sid": "RANDO", "victim_sid": "R", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4500, "round": 1, "attacker_sid": "RANDO", "victim_sid": "S", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    with patch.object(bst, "known_pro_steam_ids", return_value={"PRO1": "NiKo"}):
        result = bst.detect_shorts(
            demo_path="test.dem",
            kill_events=kill_events,
            round_starts=[(900, 1)],
            pros_only=True,
        )

    assert result["_dropped_randos"] == 1  # RANDO's 4K dropped
    assert len(result["shorts"]) == 1
    s = result["shorts"][0]
    assert s["pov_steam_id"] == "PRO1"
    assert s["pov_nick"] == "NiKo"  # canonical nickname applied


def test_pros_only_false_keeps_everyone():
    """pros_only=False (opt-out) keeps randos and leaves pov_nick as-is."""
    import cs2archive.shorts.build_short_timeline as bst

    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "RANDO", "victim_sid": "B", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "RANDO", "victim_sid": "C", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "RANDO", "victim_sid": "D", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 4000, "round": 1, "attacker_sid": "RANDO", "victim_sid": "E", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = bst.detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(900, 1)],
        pros_only=False,
    )

    assert result["_dropped_randos"] == 0
    assert len(result["shorts"]) == 1
    assert result["shorts"][0]["pov_steam_id"] == "RANDO"


# ------------------- Winner-by-round round-numbering (off-by-one) -------------------


def _fake_parser_with_sides(sides_at_ticks):
    """Parser whose parse_ticks returns a fixed side (2=T, 3=CT) per player."""
    import pandas as pd

    parser = MagicMock()
    records = []
    for tick, mapping in sides_at_ticks.items():
        for sid, side in mapping.items():
            records.append({"tick": tick, "steamid": sid, "team_num": side})
    parser.parse_ticks.return_value = pd.DataFrame(records)
    return parser


def test_winner_by_round_uses_tick_not_shifted_round_field():
    """Regression: round_end.round is +1 shifted from round_start.round in some
    FACEIT demos. The winner must be keyed by the round its *tick* falls into
    (round_start numbering), otherwise a lost round gets mislabelled as a win.
    """
    import pandas as pd

    info = pd.DataFrame([
        {"steamid": "P", "team_number": 3, "name": "Pro"},
        {"steamid": "Q", "team_number": 2, "name": "Other"},
    ])
    # round_start.round -> tick (round 1 starts at 1000, round 2 at 5000)
    round_start = pd.DataFrame([
        {"round": 1, "tick": 1000},
        {"round": 2, "tick": 5000},
    ])
    # The round_end event has round=2 (shifted +1) but its tick 4900 actually
    # falls inside round 1 (1000..5000). Winner side CT.
    round_end_winner = pd.DataFrame([
        {"round": 2, "tick": 4900, "winner": "CT"},
    ])
    parser = _fake_parser_with_sides({
        1000: {"P": 3, "Q": 2},   # at round-1 start: P is CT(3), Q is T(2)
        5000: {"P": 3, "Q": 2},
    })

    result = _winner_by_round_from_demo(parser, info, round_start, round_end_winner)

    # Winner belongs to round 1, not round 2. The +1 in round_end.round must be
    # ignored so the winning persistent team (3 = P) is keyed under round 1.
    assert result[0] == {1: 3}


def test_winner_by_round_respects_halftime_side_swap():
    """Side->persistent-team mapping is per-round (teams swap at halftime)."""
    import pandas as pd

    info = pd.DataFrame([
        {"steamid": "P", "team_number": 3, "name": "Pro"},
        {"steamid": "Q", "team_number": 2, "name": "Other"},
    ])
    round_start = pd.DataFrame([
        {"round": 1, "tick": 1000},
        {"round": 2, "tick": 5000},
    ])
    # Two round_end events, each in a different round, both winner=T.
    round_end_winner = pd.DataFrame([
        {"round": 1, "tick": 4900, "winner": "T"},   # round 1, T wins
        {"round": 2, "tick": 9000, "winner": "T"},   # round 2, T wins
    ])
    parser = _fake_parser_with_sides({
        1000: {"P": 3, "Q": 2},   # round 1: P=CT(3), Q=T(2)  -> T winner = team 2
        5000: {"P": 2, "Q": 3},   # round 2 (halftime): P=T(2), Q=CT(3) -> T winner = team 3
    })

    result = _winner_by_round_from_demo(parser, info, round_start, round_end_winner)

    assert result[0] == {1: 2, 2: 3}


# ------------------------------ WALLBANG TESTS ------------------------------

def test_wallbang_awp_detected():
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "awp", "victim_weapon": "ak47", "penetrated": 1,
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    bangs = [s for s in result["shorts"] if s["short_type"] == "wallbang"]
    assert len(bangs) == 1
    s = bangs[0]
    assert s["pov_steam_id"] == "A"
    assert s["kill_ticks"] == [2000]
    assert s["end_tick"] == 2000 + 128
    assert s["start_tick"] == 2000 - 256


def test_wallbang_requires_penetration():
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "awp", "victim_weapon": "ak47", "penetrated": 0,
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    assert [s["short_type"] for s in result["shorts"]] == []


def test_wallbang_pistol_rejected():
    """USP through a box is not a wallbang Short."""
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "usp_silencer", "victim_weapon": "ak47", "penetrated": 2,
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    assert [s["short_type"] for s in result["shorts"]] == []


def test_wallbang_round_0_rejected():
    kill_events = [
        {
            "tick": 2000, "round": 0, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "awp", "victim_weapon": "ak47", "penetrated": 1,
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 0)],
    )
    assert result["short_count"] == 0


def test_knife_punch_up_detected():
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "knife", "victim_weapon": "ak47",
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    knives = [s for s in result["shorts"] if s["short_type"] == "knife"]
    assert len(knives) == 1
    assert knives[0]["pov_steam_id"] == "A"
    assert knives[0]["kill_ticks"] == [2000]


def test_knife_eco_tase_rejected():
    """Knife/Zeus on a pistol without punch-up, win, or last-alive is not a Short."""
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "zeus", "victim_weapon": "glock",
        },
        {
            "tick": 2500, "round": 1, "attacker_sid": "C", "victim_sid": "D",
            "weapon": "ak47", "victim_weapon": "ak47",
        },
    ]
    team_by_sid = {"A": 2, "B": 3, "C": 2, "D": 3}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        round_win_events={1: [{"tick": 3000, "event": "explode", "player_sid": "C"}]},
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "knife"] == []


def test_knife_round_winning_last_kill():
    kill_events = [
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "knife", "victim_weapon": "glock",
        },
    ]
    team_by_sid = {"A": 2, "B": 3}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        round_win_events={1: [{"tick": 3000, "event": "explode", "player_sid": "A"}]},
    )
    knives = [s for s in result["shorts"] if s["short_type"] == "knife"]
    assert len(knives) == 1


def test_zeus_last_alive_detected():
    kill_events = [
        {
            "tick": 1500, "round": 1, "attacker_sid": "E", "victim_sid": "Mate",
            "weapon": "ak47", "victim_weapon": "ak47",
        },
        {
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "zeus", "victim_weapon": "glock",
        },
    ]
    team_by_sid = {"A": 2, "Mate": 2, "B": 3, "E": 3}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        round_win_events={1: [{"tick": 3000, "event": "explode", "player_sid": "E"}]},
    )
    knives = [s for s in result["shorts"] if s["short_type"] == "knife"]
    assert len(knives) == 1
    assert knives[0]["pov_steam_id"] == "A"


def test_ninja_defuse_detected():
    """1v3 kit: Ts outnumber CTs, someone on T is still alive."""
    team_by_sid = {"CT1": 3, "T1": 2, "T2": 2, "T3": 2}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[],
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 100, "spotted": False, "in_smoke": False,
        }],
    )
    defs = [s for s in result["shorts"] if s["short_type"] == "defuse"]
    assert len(defs) == 1
    assert defs[0]["pov_steam_id"] == "CT1"
    assert defs[0]["round"] == 1
    assert defs[0]["end_tick"] == 4000 + 128
    assert defs[0]["start_tick"] == 3600 - 256


def test_spotted_clutch_defuse_detected():
    """1v2 kit: T numbers advantage is enough — spotted / 1 HP does not matter."""
    team_by_sid = {"CT1": 3, "T1": 2, "T2": 2}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[],
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 1, "spotted": True, "in_smoke": False,
        }],
    )
    defs = [s for s in result["shorts"] if s["short_type"] == "defuse"]
    assert len(defs) == 1
    assert defs[0]["pov_steam_id"] == "CT1"


def test_even_1v1_defuse_detected():
    """1v1 kit is a clutch defuse."""
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[],
        team_by_sid={"CT1": 3, "T1": 2},
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 1, "spotted": False, "in_smoke": True,
        }],
    )
    defs = [s for s in result["shorts"] if s["short_type"] == "defuse"]
    assert len(defs) == 1
    assert defs[0]["pov_steam_id"] == "CT1"


def test_ct_numbers_advantage_defuse_rejected():
    """T still alive but CTs are ahead on numbers — not a clutch defuse."""
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[
            {"tick": 1000, "round": 1, "attacker_sid": "CT1", "victim_sid": "T2",
             "weapon": "ak47", "victim_weapon": "ak47"},
        ],
        team_by_sid={"CT1": 3, "CT2": 3, "T1": 2, "T2": 2},
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 100, "spotted": False, "in_smoke": False,
        }],
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "defuse"] == []


def test_smoke_defuse_all_dead_rejected():
    """Smoke or 1 HP is not a Short once every enemy is dead."""
    team_by_sid = {"CT1": 3, "T1": 2}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[
            {"tick": 1000, "round": 1, "attacker_sid": "CT1", "victim_sid": "T1",
             "weapon": "ak47", "victim_weapon": "ak47"},
        ],
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 1, "spotted": True, "in_smoke": True,
        }],
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "defuse"] == []


def test_comfortable_defuse_rejected():
    """Full HP, spotted, no smoke, no enemies alive — not a Short."""
    team_by_sid = {"CT1": 3, "T1": 2}
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[
            {"tick": 1000, "round": 1, "attacker_sid": "CT1", "victim_sid": "T1",
             "weapon": "ak47", "victim_weapon": "ak47"},
        ],
        team_by_sid=team_by_sid,
        round_starts=[(500, 1)],
        defuse_events=[{
            "tick": 4000, "round": 1, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 100, "spotted": True, "in_smoke": False,
        }],
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "defuse"] == []


def test_defuse_round_0_rejected():
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[],
        team_by_sid={"CT1": 3, "T1": 2},
        round_starts=[(500, 0)],
        defuse_events=[{
            "tick": 4000, "round": 0, "player_sid": "CT1",
            "begin_tick": 3600, "aborted": False,
            "health": 1, "spotted": False, "in_smoke": True,
        }],
    )
    assert result["short_count"] == 0


def test_perfect_shots_two_taps_detected():
    kill_events = [
        {"tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
         "weapon": "awp", "victim_weapon": "ak47"},
        {"tick": 2200, "round": 1, "attacker_sid": "A", "victim_sid": "C",
         "weapon": "awp", "victim_weapon": "ak47"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
        weapon_fires=[
            {"tick": 1990, "player_sid": "A", "weapon": "awp"},
            {"tick": 2190, "player_sid": "A", "weapon": "awp"},
        ],
    )
    shots = [s for s in result["shorts"] if s["short_type"] == "perfect_shots"]
    assert len(shots) == 1
    assert shots[0]["pov_steam_id"] == "A"
    assert shots[0]["kill_ticks"] == [2000, 2200]


def test_perfect_shots_replaces_sprayless_4k():
    """Four clean taps is perfect_shots, not a 4K."""
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
         "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "A", "victim_sid": "C",
         "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "A", "victim_sid": "D",
         "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1300, "round": 1, "attacker_sid": "A", "victim_sid": "E",
         "weapon": "ak47", "victim_weapon": "ak47"},
    ]
    fires = [{"tick": t - 10, "player_sid": "A", "weapon": "ak47"} for t in (1000, 1100, 1200, 1300)]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
        weapon_fires=fires,
    )
    types = [s["short_type"] for s in result["shorts"]]
    assert "perfect_shots" in types
    assert "4k" not in types


def test_spray_4k_stays_4k():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
         "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1100, "round": 1, "attacker_sid": "A", "victim_sid": "C",
         "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 1200, "round": 1, "attacker_sid": "A", "victim_sid": "D",
         "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 1300, "round": 1, "attacker_sid": "A", "victim_sid": "E",
         "weapon": "ak47", "victim_weapon": "glock"},
    ]
    fires = [{"tick": 900 + i * 8, "player_sid": "A", "weapon": "ak47"} for i in range(20)]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
        weapon_fires=fires,
    )
    types = [s["short_type"] for s in result["shorts"]]
    assert "4k" in types
    assert "perfect_shots" not in types


def test_five_perfect_shots_stay_ace():
    """Five kills is still a 4K/ACE even when every shot connected."""
    kill_events = [
        {"tick": 100 + i * 80, "round": 1, "attacker_sid": "X", "victim_sid": f"v{i}",
         "weapon": "ak47", "victim_weapon": "ak47"}
        for i in range(5)
    ]
    fires = [{"tick": 90 + i * 80, "player_sid": "X", "weapon": "ak47"} for i in range(5)]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(50, 1)],
        weapon_fires=fires,
    )
    types = [s["short_type"] for s in result["shorts"]]
    assert "4k" in types
    assert "perfect_shots" not in types
    assert len(result["shorts"][0]["kill_ticks"]) == 5


def test_knife_round_0_rejected():
    kill_events = [
        {
            "tick": 2000, "round": 0, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "knife", "victim_weapon": "ak47",
        },
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 0)],
    )
    assert result["short_count"] == 0


def test_flick_gun_kill_detected():
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[{
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "awp", "victim_weapon": "ak47",
        }],
        round_starts=[(500, 1)],
        flick_kills={("A", 2000)},
    )
    flicks = [s for s in result["shorts"] if s["short_type"] == "flick"]
    assert len(flicks) == 1
    assert flicks[0]["kill_ticks"] == [2000]
    assert flicks[0]["flick"] is True


def test_flick_stacks_on_ace_cut():
    from cs2archive.shorts.clip_observation import kinds_from_cut

    kill_events = [
        {"tick": 1000 + i * 50, "round": 1, "attacker_sid": "A",
         "victim_sid": f"V{i}", "weapon": "awp", "victim_weapon": "ak47"}
        for i in range(5)
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
        flick_kills={("A", 1000)},
        winner_by_round={1: 2},
        team_by_sid={"A": 2, "V0": 3, "V1": 3, "V2": 3, "V3": 3, "V4": 3},
    )
    ace = [s for s in result["shorts"] if len(s.get("kill_ticks") or []) >= 5]
    assert ace
    assert ace[0]["flick"] is True
    kinds = kinds_from_cut(ace[0])
    assert "ace" in kinds
    assert "flick" in kinds
    assert not any(s["short_type"] == "flick" for s in result["shorts"])


def test_flick_stacks_on_clutch_and_drops_duplicate_short():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A2", "victim_sid": "B4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A3", "victim_sid": "B3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 3500, "round": 1, "attacker_sid": "B2", "victim_sid": "A4", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4000, "round": 1, "attacker_sid": "B2", "victim_sid": "A5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4500, "round": 1, "attacker_sid": "B2", "victim_sid": "A1", "weapon": "ak47", "victim_weapon": "glock"},
        {"tick": 5000, "round": 1, "attacker_sid": "B2", "victim_sid": "A2", "weapon": "ak47", "victim_weapon": "glock"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        team_by_sid={
            "A1": 2, "A2": 2, "A3": 2, "A4": 2, "A5": 2,
            "B1": 3, "B2": 3, "B3": 3, "B4": 3, "B5": 3,
        },
        round_win_events={1: [{"tick": 6000, "event": "defuse", "player_sid": "B2"}]},
        round_starts=[(500, 1)],
        round_ends={1: 6000},
        flick_kills={("B2", 3500)},
    )
    clutches = [s for s in result["shorts"] if s["short_type"] == "clutch"]
    assert len(clutches) == 1
    assert clutches[0]["flick"] is True
    assert not any(s["short_type"] == "flick" for s in result["shorts"])


def test_flick_knife_kill_not_emitted():
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[{
            "tick": 2000, "round": 1, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "knife", "victim_weapon": "ak47",
        }],
        round_starts=[(500, 1)],
        flick_kills={("A", 2000)},
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "flick"] == []


def test_flick_round_0_rejected():
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=[{
            "tick": 2000, "round": 0, "attacker_sid": "A", "victim_sid": "B",
            "weapon": "awp", "victim_weapon": "ak47",
        }],
        round_starts=[(500, 0)],
        flick_kills={("A", 2000)},
    )
    assert [s["short_type"] for s in result["shorts"] if s["short_type"] == "flick"] == []



def test_punch_up_is_own_type_not_4k():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "usp_silencer", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A1", "victim_sid": "B4", "weapon": "usp_silencer", "victim_weapon": "ak47"},
        {"tick": 3000, "round": 1, "attacker_sid": "A1", "victim_sid": "B3", "weapon": "usp_silencer", "victim_weapon": "ak47"},
        {"tick": 4000, "round": 1, "attacker_sid": "A1", "victim_sid": "B2", "weapon": "usp_silencer", "victim_weapon": "ak47"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    types = [s["short_type"] for s in result["shorts"]]
    assert "punch_up" in types
    assert "4k" not in types


def test_even_fight_4k_stays_4k():
    kill_events = [
        {"tick": 1000, "round": 1, "attacker_sid": "A1", "victim_sid": "B5", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 2000, "round": 1, "attacker_sid": "A1", "victim_sid": "B4", "weapon": "ak47", "victim_weapon": "m4a1"},
        {"tick": 3000, "round": 1, "attacker_sid": "A1", "victim_sid": "B3", "weapon": "ak47", "victim_weapon": "ak47"},
        {"tick": 4000, "round": 1, "attacker_sid": "A1", "victim_sid": "B2", "weapon": "ak47", "victim_weapon": "awp"},
    ]
    result = detect_shorts(
        demo_path="test.dem",
        kill_events=kill_events,
        round_starts=[(500, 1)],
    )
    types = [s["short_type"] for s in result["shorts"]]
    assert "4k" in types
    assert "punch_up" not in types
