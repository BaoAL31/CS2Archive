"""Popular-event filter for Allstar/HLTV Clip Observation scrape."""

from __future__ import annotations

import sys
from pathlib import Path


from cs2archive.shorts.popular_events import is_popular_event


def test_blast_porto_and_ewc_and_major_kept():
    assert is_popular_event("blast-open-porto-2026")
    assert is_popular_event("esports-world-cup-2026")
    assert is_popular_event("iem-cologne-major-2026")
    assert is_popular_event("pgl-major-2026")
    assert is_popular_event("iem-beijing-2026")


def test_blast_rivals_kept():
    """BLAST Rivals is top-tier BLAST; it was missing from _INCLUDE until 2026-11-15.

    The omission dropped the entire Season 2 event from the pool, so the picker
    reported no recent m0NESY clip while the store held three.
    """
    assert is_popular_event("g2-vs-falcons-blast-rivals-2026-season-2")
    assert is_popular_event("legacy-vs-falcons-blast-rivals-2026-season-2")
    assert is_popular_event("blast-rivals-2026-season-1")


def test_cct_and_qualifiers_dropped():
    assert not is_popular_event("cct-season-3")
    assert not is_popular_event("blast-open-porto-2026-closed-qualifier")
    assert not is_popular_event("esl-challenger-league")
    assert not is_popular_event("iem-cologne-major-2026-european-qualifier")
    assert not is_popular_event("blast-open-singapore-2027")
    assert not is_popular_event("circuit-x-blast-open-porto-2026-north-america-rising-event")
