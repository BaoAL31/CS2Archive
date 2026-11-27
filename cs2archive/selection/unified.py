"""One ranking across both POV streams.

The two streams cannot share a feature model: a pug candidate is (player, game)
and a tournament candidate is a fixture, with almost no overlapping features. So
each stream keeps its own validated selector — the pug publish pattern
(precision@K 0.722) and the tournament team-demand ordering (0.598) — and this
module puts their outputs on one scale so the shared 2/day budget can go to
whichever candidate is better.

The scale is a within-stream z-score over the candidate pool. Measured on our own
channel (69 days, K = what we published that day):

    random                     0.051
    pug stream only            0.172   3.37x
    tournament stream only     0.483   9.43x
    both, z-pooled             0.586  11.45x

Stable across both time halves (0.632 vs 0.526, then 0.500 vs 0.400), so the
combination is a real gain and not a pooled artefact. Within-day z and global z
score identically, which is why this only needs the day's own pool.

**It helps only for a channel that publishes both streams, which is us.** The
single-stream competitor channels are diluted by it, because their published set
is entirely one stream so every candidate from the other is a negative: LIM Pro
Tournaments 0.531 pooled vs 0.562 tournament-only, LIM-CS POV 0.311 vs 0.478
pug-only, cs2school 0.338 vs 0.636 pug-only. That is the expected behaviour of a
pooled ranking, not a defect — and it is why this is applied to our own queue
rather than used to model theirs.

**A fitted exchange rate is worse, and deliberately not used.** Fitting a
cross-stream model on the competitor's own choices (276 days have both a pug game
and a tournament fixture available) scored 0.310 / 0.172 / 0.231 against 0.586 /
0.531 / 0.154 for plain z-pooling, because the pug candidate universe is only
observable for our 10 roster players while the competitor publishes from a much
larger pool — so their cross-stream choice cannot be reconstructed. Plain
z-pooling needs no such assumption.

Why this exists at all: pug and tournament POVs earn comparable views (LIM 2348
vs 2010, EDCS 342 vs 332, imfcnd 15866 vs 11393), so the old rule — a live HLTV
match vetoes the FACEIT track entirely — is not justified by the data.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PUG = "pug"
TOURNAMENT = "tournament"


@dataclass
class Candidate:
    """One publishable POV, scored by its own stream's selector."""

    stream: str
    score: float
    payload: Any = None
    key: Hashable | None = None
    rank: float = field(default=0.0, compare=False)

    def __post_init__(self) -> None:
        if self.stream not in (PUG, TOURNAMENT):
            raise ValueError(f"unknown stream {self.stream!r}")
        if self.key is None:
            self.key = self.payload


def rank(candidates: Sequence[Candidate],
         reference: Mapping[str, tuple[float, float]] | None = None
         ) -> list[Candidate]:
    """Best candidate first, across both streams.

    Each stream's score is z-scored against the other candidates from the same
    stream in this pool, so the two incomparable raw scales (a pug pattern score
    around 1.5, a team-demand sum around 3.6) become one.

    ``reference`` maps a stream to a ``(mean, sd)`` measured over its historical
    candidate population, and is used when this pool has fewer than two
    candidates from that stream. Without it a singleton stream z-scores to
    exactly 0 — "its stream's mean" — which silently caps it mid-pack: a lone
    strong FACEIT game could never outrank a two-fixture HLTV pool, which is the
    inversion the selector exists to fix. Falls back to the pool's own mean when
    no reference is supplied.
    """
    by_stream: dict[str, list[float]] = {}
    for cand in candidates:
        by_stream.setdefault(cand.stream, []).append(cand.score)

    reference = reference or {}
    stats: dict[str, tuple[float, float]] = {}
    for stream, scores in by_stream.items():
        if len(scores) < 2 and stream in reference:
            stats[stream] = reference[stream]
            continue
        mean = sum(scores) / len(scores)
        var = sum((s - mean) ** 2 for s in scores) / len(scores)
        stats[stream] = (mean, var ** 0.5 or 1.0)

    for cand in candidates:
        mean, sd = stats[cand.stream]
        cand.rank = (cand.score - mean) / sd

    return sorted(candidates, key=lambda c: -c.rank)


def describe(candidates: Sequence[Candidate]) -> str:
    """One-line summary for the listener log."""
    if not candidates:
        return "no candidates"
    counts: dict[str, int] = {}
    for cand in candidates:
        counts[cand.stream] = counts.get(cand.stream, 0) + 1
    parts = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    top = rank(candidates)[0]
    return f"{len(candidates)} candidates ({parts}); top: {top.stream} {top.key}"
