"""Seams for the cross-stream ranking."""
from __future__ import annotations

import pytest

from cs2archive.selection import Candidate, describe, rank
from cs2archive.selection.unified import PUG, TOURNAMENT


def _cand(stream, score, key=None):
    return Candidate(stream=stream, score=score, key=key)


def test_rank_puts_the_best_candidate_first():
    cands = [_cand(PUG, 1.0, "a"), _cand(PUG, 3.0, "b"), _cand(PUG, 2.0, "c")]
    assert [c.key for c in rank(cands)] == ["b", "c", "a"]


def test_rank_rejects_an_unknown_stream():
    with pytest.raises(ValueError):
        Candidate(stream="shorts", score=1.0)


def test_rank_normalises_across_streams():
    # a pug score of 3.0 and a tournament score of 3.0 are NOT comparable raw:
    # each is z-scored against its own stream, so the stream with the tighter
    # spread wins the top slot
    cands = [
        _cand(PUG, 1.0), _cand(PUG, 2.0), _cand(PUG, 3.0),
        _cand(TOURNAMENT, 3.0), _cand(TOURNAMENT, 3.1),
    ]
    ranked = rank(cands)
    assert ranked[0].stream == PUG
    assert ranked[0].score == 3.0


def test_rank_handles_a_single_candidate_in_a_stream():
    # no spread within the stream, so it sits at its stream mean (z = 0)
    cands = [_cand(PUG, 5.0), _cand(TOURNAMENT, 1.0), _cand(TOURNAMENT, 2.0)]
    ranked = rank(cands)
    pug = next(c for c in ranked if c.stream == PUG)
    assert pug.rank == 0.0


def test_rank_handles_identical_scores_without_dividing_by_zero():
    cands = [_cand(PUG, 2.0), _cand(PUG, 2.0)]
    ranked = rank(cands)
    assert all(c.rank == 0.0 for c in ranked)


def test_rank_of_an_empty_pool_is_empty():
    assert rank([]) == []


def test_describe_counts_streams_and_names_the_top():
    cands = [_cand(PUG, 1.0, "game-1"), _cand(TOURNAMENT, 9.0, "fx-1")]
    text = describe(cands)
    assert "2 candidates" in text
    assert "1 pug" in text and "1 tournament" in text
    assert "top:" in text


def test_describe_handles_an_empty_pool():
    assert describe([]) == "no candidates"
