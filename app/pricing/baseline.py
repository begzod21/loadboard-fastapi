"""Base price curve: minimum charge plus a per-mile rate, per vehicle class.

In log space this is a parabola over log(miles). Quantile models learn the deviation
from this curve, so a sparse lane falls back to a sensible shape.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

import numpy as np

# Vehicle class -> [a, b, c] for a + b*log(miles) + c*log(miles)^2.
Baseline = dict[str, list[float]]


def fit_baseline(frame: Any, weights: np.ndarray) -> Baseline:
    """Weighted fit over bids. ``frame`` needs vehicle_class, miles and bid_price columns."""
    curves: Baseline = {}
    for klass in sorted(set(frame.vehicle_class)):
        rows = (frame.vehicle_class == klass).to_numpy()
        log_miles = np.log(frame.miles.to_numpy()[rows])
        design = np.column_stack([np.ones(rows.sum()), log_miles, log_miles**2])
        root = np.sqrt(weights[rows])
        solution, *_ = np.linalg.lstsq(
            design * root[:, None], np.log(frame.bid_price.to_numpy()[rows]) * root, rcond=None
        )
        curves[klass] = [float(value) for value in solution]
    return curves


def log_price(baseline: Mapping[str, list[float]], klass: str, miles: float) -> float:
    a, b, c = baseline[klass]
    log_miles = math.log(miles)
    return a + b * log_miles + c * log_miles**2


def log_baseline(
    baseline: Mapping[str, list[float]], classes: Iterable[str], miles: Iterable[float]
) -> np.ndarray:
    return np.array(
        [log_price(baseline, klass, distance) for klass, distance in zip(classes, miles, strict=True)]
    )
