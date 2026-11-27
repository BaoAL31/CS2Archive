"""Seams for the shared selection metrics and fit."""
from __future__ import annotations

import math

import pytest

from cs2archive.selection import (
    Weights,
    auc,
    expected_precision_at_k,
    fit_logistic,
    lift,
    precision_at_k,
)


def test_precision_at_k_perfect_selector_scores_one():
    # published items are also the highest scored
    bucket = [("a", True), ("b", True), ("c", False), ("d", False)]
    assert precision_at_k([bucket], lambda x: {"a": 4, "b": 3, "c": 2, "d": 1}[x]) == 1.0


def test_precision_at_k_inverted_selector_scores_zero():
    bucket = [("a", True), ("b", True), ("c", False), ("d", False)]
    assert precision_at_k([bucket], lambda x: {"a": 1, "b": 2, "c": 3, "d": 4}[x]) == 0.0


def test_precision_at_k_skips_buckets_with_nothing_published():
    empty = [("a", False), ("b", False)]
    good = [("c", True), ("d", False)]
    assert precision_at_k([empty, good], lambda x: {"c": 2, "d": 1}.get(x, 0)) == 1.0


def test_precision_at_k_keeps_buckets_no_larger_than_the_pick_count():
    # they published everything in the pool, so any pick scores 1.0. Kept rather
    # than skipped: the shipped pug number includes these buckets, and dropping
    # them would silently move the baseline it is compared against.
    bucket = [("a", True), ("b", True)]
    assert precision_at_k([bucket], lambda x: 0.0) == 1.0


def test_expected_precision_at_k_matches_the_closed_form():
    # n=4, k=2 -> expected overlap 2*2/4 = 1.0 out of k=2 -> 0.5
    bucket = [("a", True), ("b", True), ("c", False), ("d", False)]
    assert expected_precision_at_k([bucket]) == pytest.approx(0.5)


def test_expected_precision_at_k_is_the_average_of_random_picks():
    bucket = [("a", True), ("b", False), ("c", False), ("d", False)]
    # n=4, k=1 -> 1/4
    assert expected_precision_at_k([bucket]) == pytest.approx(0.25)


def test_lift_is_precision_over_baseline():
    assert lift(0.726, 0.398) == pytest.approx(1.824, abs=1e-3)
    assert lift(0.5, 0.0) == 0.0


def test_auc_perfect_and_inverted():
    assert auc([3, 2, 1, 0], [True, True, False, False]) == 1.0
    assert auc([0, 1, 2, 3], [True, True, False, False]) == 0.0


def test_auc_ties_count_half():
    assert auc([1, 1], [True, False]) == 0.5


def test_auc_is_nan_without_both_classes():
    assert math.isnan(auc([1, 2], [True, True]))


def test_weights_score_is_a_dot_product_plus_bias():
    w = Weights({"rating": 2.0, "kills": 0.5}, bias=1.0)
    assert w.score({"rating": 1.5, "kills": 20}) == pytest.approx(2.0 * 1.5 + 0.5 * 20 + 1.0)


def test_weights_score_treats_missing_features_as_zero():
    w = Weights({"rating": 2.0}, bias=0.0)
    assert w.score({}) == 0.0


def test_weights_ranked_is_largest_magnitude_first():
    w = Weights({"a": 0.1, "b": -3.0, "c": 1.0})
    assert [name for name, _ in w.ranked()] == ["b", "c", "a"]


def test_fit_logistic_recovers_the_separating_direction():
    rows = [{"x": 0.0}, {"x": 0.1}, {"x": 0.2}, {"x": 9.0}, {"x": 9.1}, {"x": 9.2}]
    labels = [False, False, False, True, True, True]
    w = fit_logistic(rows, labels, ["x"])
    assert w.weights["x"] > 0
    assert w.score({"x": 9.0}) > w.score({"x": 0.0})


def test_fit_logistic_returns_zero_weights_for_a_single_class():
    w = fit_logistic([{"x": 1.0}, {"x": 2.0}], [True, True], ["x"])
    assert w.weights == {"x": 0.0}
    assert w.bias == 0.0


def test_fit_logistic_handles_a_constant_feature():
    rows = [{"x": 1.0, "const": 5.0}, {"x": 9.0, "const": 5.0}]
    w = fit_logistic(rows, [False, True], ["x", "const"])
    assert math.isfinite(w.weights["const"])
