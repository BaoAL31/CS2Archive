"""Kill density: the rule that stops a slow 5K outranking a tight 4K.

Regression guard for the 2026-11-13 pick, where zorte's Ancient ace (5 kills
over 45.2s, one 29.1s hole) was ranked above PR's Mirage 4K (4 USP headshots in
3.5s) because the ace had more kills and a better label.
"""

from __future__ import annotations

from cs2archive.shorts import kill_density as kd

TICKRATE = 64

# Real kill ticks from the two clips that produced the bad pick.
ZORTE_ACE = [118549, 120411, 121090, 121090, 121439]
PR_4K = [107253, 107322, 107408, 107476]


def _gaps(ticks: list[int]) -> list[float]:
    return [round((b - a) / TICKRATE, 2) for a, b in zip(ticks, ticks[1:])]


def _span(ticks: list[int]) -> float:
    return round((ticks[-1] - ticks[0]) / TICKRATE, 2)


def test_dead_air_counts_only_the_seconds_beyond_the_grace():
    assert kd.dead_air_seconds([1.0, 2.0, 3.0]) == 0.0
    assert kd.dead_air_seconds([5.0]) == 2.0
    assert kd.dead_air_seconds([3.0, 4.5, 10.0]) == 0.0 + 1.5 + 7.0


def test_dead_air_is_zero_for_a_tight_burst():
    assert kd.dead_air_seconds(_gaps(PR_4K)) == 0.0


def test_seconds_per_kill_is_none_for_a_single_kill():
    assert kd.seconds_per_kill(0.0, 1) is None
    assert kd.seconds_per_kill(0.0, 0) is None


def test_seconds_per_kill_uses_the_gaps_not_the_kill_count():
    # 4 kills -> 3 gaps, so a 3.48s span is 1.16s per kill, not 0.87s.
    assert kd.seconds_per_kill(_span(PR_4K), len(PR_4K)) == 1.16


def test_max_gap_seconds_reports_the_worst_hole():
    assert kd.max_gap_seconds(_gaps(ZORTE_ACE)) == 29.09
    assert kd.max_gap_seconds([]) is None


def test_the_ace_loses_to_the_4k_on_density():
    """The whole point: 5 kills with dead air must not beat 4 kills without."""
    ace_gaps = _gaps(ZORTE_ACE)
    fourk_gaps = _gaps(PR_4K)
    ace_spk = kd.seconds_per_kill(_span(ZORTE_ACE), len(ZORTE_ACE))
    fourk_spk = kd.seconds_per_kill(_span(PR_4K), len(PR_4K))

    assert len(ZORTE_ACE) > len(PR_4K), "the ace does have more kills"
    assert kd.dead_air_seconds(ace_gaps) > 0
    assert kd.dead_air_seconds(fourk_gaps) == 0
    assert ace_spk > fourk_spk * 5, f"{ace_spk} vs {fourk_spk}"


def test_hook_scorer_and_picker_share_the_grace_constant():
    """One definition of dead air, or the two products drift apart again."""
    from cs2archive.pov import build_hook_timeline as hook

    assert hook.DEAD_AIR_GRACE_S is kd.DEAD_AIR_GRACE_S
