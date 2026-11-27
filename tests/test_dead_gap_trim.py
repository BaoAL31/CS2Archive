"""Dead-gap cut plan (no ffmpeg)."""

from __future__ import annotations

import sys
from pathlib import Path


from cs2archive.shorts.dead_gap_trim import GAP_MIN, KEEP_AFTER_KILL, RESUME_BEFORE_KILL, plan_cuts


def test_no_cut_when_kills_are_tight():
    assert plan_cuts([1.0, 3.0, 8.0], 20.0) == []


def test_cuts_gap_at_threshold():
    kills = [2.0, 2.0 + GAP_MIN]
    cuts = plan_cuts(kills, 80.0)
    assert len(cuts) == 1
    cs, ce = cuts[0]
    assert cs == 2.0 + KEEP_AFTER_KILL
    assert ce == kills[1] - RESUME_BEFORE_KILL


def test_cmtry_style_long_middle_gap():
    kills = [5.0, 8.2, 8.6, 125.7]
    cuts = plan_cuts(kills, 127.2)
    assert len(cuts) == 1
    cs, ce = cuts[0]
    assert cs == 8.6 + KEEP_AFTER_KILL
    assert ce == 125.7 - RESUME_BEFORE_KILL
    assert (ce - cs) > 90


def test_shorts_tuning_catches_a_just_under_30s_hole():
    """zorte's Ancient ace: a 29.09s hole used to score zero treatment.

    The old 30s threshold was a cliff — 29.09s was untouched while 30.01s lost
    15s. A Short is 10-25s, so 8s of nothing is already a third of the budget.
    """
    kills = [0.0, 29.09, 39.70, 39.70, 45.16]
    cuts = plan_cuts(kills, 51.17)
    assert len(cuts) == 2  # the 29.09s hole and the 10.61s hole
    assert cuts[0] == (KEEP_AFTER_KILL, 29.09 - RESUME_BEFORE_KILL)
    assert cuts[1] == (29.09 + KEEP_AFTER_KILL, 39.70 - RESUME_BEFORE_KILL)


def test_shorts_tuning_leaves_a_tight_burst_alone():
    """PR's USP 4K: 1.08/1.34/1.06s spacing must survive untouched."""
    assert plan_cuts([0.0, 1.08, 2.42, 3.48], 9.48) == []


def test_a_cut_leaves_about_four_seconds_not_fifteen():
    """The retained floor per gap is what makes a Short feel dead."""
    assert KEEP_AFTER_KILL + RESUME_BEFORE_KILL <= 5.0
