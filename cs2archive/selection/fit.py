"""Shared logistic fit for the POV selectors.

Both selectors are "learn the competitor's publish decision from features, then
rank by the fitted score". The features differ per product; the fit does not.

Deliberately small: standardise, fit, un-standardise so the returned weights
apply to raw feature values. That keeps the shipped scorer a plain dot product
with no scaler to carry around, which is what ``_pattern_score`` already is.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np


@dataclass
class Weights:
    """A fitted linear score over named features."""

    weights: dict[str, float] = field(default_factory=dict)
    bias: float = 0.0

    def score(self, features: dict[str, float]) -> float:
        return sum(w * features.get(name, 0.0)
                   for name, w in self.weights.items()) + self.bias

    def ranked(self) -> list[tuple[str, float]]:
        """Weights largest-magnitude first, for reporting."""
        return sorted(self.weights.items(), key=lambda kv: -abs(kv[1]))


def fit_logistic(
    rows: Sequence[dict[str, float]],
    labels: Sequence[bool | int],
    feature_names: Sequence[str],
    *,
    C: float = 1.0,
) -> Weights:
    """Fit a linear score that separates published from rejected rows.

    ``rows`` are raw feature dicts, ``labels`` the publish decision. The fit is
    standardised internally so features on different scales (a rating near 1.2
    next to kills near 25) are not penalised by the regulariser, then
    un-standardised so the returned weights apply to raw values.
    """
    from sklearn.linear_model import LogisticRegression

    X = np.array([[float(row.get(name, 0.0)) for name in feature_names]
                  for row in rows], dtype=float)
    y = np.array([1.0 if label else 0.0 for label in labels], dtype=float)
    if X.size == 0 or y.min() == y.max():
        return Weights({name: 0.0 for name in feature_names}, 0.0)

    mu = X.mean(axis=0)
    sd = X.std(axis=0)
    sd[sd == 0] = 1.0
    model = LogisticRegression(max_iter=4000, C=C)
    model.fit((X - mu) / sd, y)

    coef = model.coef_[0]
    weights = {name: float(c / s) for name, c, s in zip(feature_names, coef, sd)}
    bias = float(model.intercept_[0] - (mu / sd * coef).sum())
    return Weights(weights, bias)
