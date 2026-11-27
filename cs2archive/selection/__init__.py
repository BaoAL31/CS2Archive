"""Shared selection machinery for the POV selectors.

The FACEIT pug selector and the HLTV tournament selector answer the same
question — which of the things we could publish do the competitor channels
publish? — so they are measured by the same code. That is what makes their
numbers comparable; the feature sets and the shipped scorers stay per-product.

See ``metrics`` for the evaluation and ``fit`` for the shared logistic fit.
"""

from cs2archive.selection.fit import Weights, fit_logistic
from cs2archive.selection.metrics import (
    auc,
    expected_precision_at_k,
    lift,
    precision_at_k,
)
from cs2archive.selection.unified import Candidate, describe, rank

__all__ = [
    "Candidate",
    "Weights",
    "auc",
    "describe",
    "expected_precision_at_k",
    "fit_logistic",
    "lift",
    "precision_at_k",
    "rank",
]
