"""Shared selection metrics.

Both POV selectors answer the same question — "of the things we could have
picked, do we pick what the competitor channels picked?" — so they must be
measured by the same code, or the numbers are not comparable.

The unit differs by product:

* FACEIT pug: a candidate is (player, game). The competitor publishes ~4.5
  videos a day out of hundreds of games, so per-game precision is the wrong
  metric: the base rate is ~17% and a perfect selector still "misses" most
  published games. What matters is precision@K — for each player-week take our
  top N games where N is how many they published that week, and count the
  overlap.
* HLTV tournament: a candidate is a fixture. Same metric, bucketed by week.

``buckets`` is the common shape: a list of buckets, each a list of
``(item, published)`` pairs. A bucket is one selection decision — one
player-week, one channel-week.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

Bucket = Sequence[tuple[Any, bool]]


def precision_at_k(
    buckets: Sequence[Bucket],
    score: Callable[[Any], float],
) -> float:
    """Overlap between our top-K picks and theirs, K = how many they published.

    Items are identified by their position in the bucket, so candidates need not
    be hashable (a pug candidate is a dict of stats).

    Buckets where they published nothing carry no information and are skipped.
    Buckets where the pool is no larger than their pick count are kept: the
    shipped pug number (0.726) includes them, and dropping them would silently
    change the baseline this is compared against.
    """
    hits = total = 0
    for bucket in buckets:
        k = sum(1 for _item, pub in bucket if pub)
        if not k:
            continue
        ranked = sorted(range(len(bucket)), key=lambda i: -score(bucket[i][0]))
        top = set(ranked[:k])
        hits += sum(1 for i, (_item, pub) in enumerate(bucket) if pub and i in top)
        total += k
    return hits / total if total else 0.0


def expected_precision_at_k(buckets: Sequence[Bucket]) -> float:
    """Random-pick control: the overlap a blind selector would get.

    For a bucket of ``n`` items with ``k`` published, a random pick of ``k``
    overlaps ``k * k / n`` in expectation. This is the baseline every score is
    read against — an absolute precision number means nothing on its own,
    because the pool size and the publish rate both vary by product.
    """
    expected = total = 0.0
    for bucket in buckets:
        k = sum(1 for _item, pub in bucket if pub)
        if not k:
            continue
        expected += k * k / len(bucket)
        total += k
    return expected / total if total else 0.0


def lift(precision: float, baseline: float) -> float:
    """How many times better than random. The comparable number across products."""
    return precision / baseline if baseline else 0.0


def auc(scores: Sequence[float], labels: Sequence[bool | int]) -> float:
    """Probability a published item outranks a rejected one.

    Independent of K and of pool size, so it is the cleanest cross-product
    comparison. 0.5 is random; below 0.5 means the score is inverted.
    """
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return float("nan")
    wins = 0.0
    for p in pos:
        for n in neg:
            if p > n:
                wins += 1.0
            elif p == n:
                wins += 0.5
    return wins / (len(pos) * len(neg))
