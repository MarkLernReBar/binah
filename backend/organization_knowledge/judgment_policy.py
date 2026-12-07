"""Threshold helpers shared by judge jobs.

Slice 1 introduces the module with ``band`` only: the rerank job deliberately
applies no hard cut, so thresholds wait for the calibration report. Slices 2
and 9 (annotation and reflection jobs) consume ``band`` to turn a probability
into a label without each job picking its own cut points.

The defaults match the reference client: 0.90 separates decisive from leaning,
0.50 separates leaning from unlikely.
"""

from __future__ import annotations

BAND_DECISIVE_DEFAULT = 0.90
BAND_FLOOR_DEFAULT = 0.50

BAND_HIGH = "high"
BAND_MIDDLING = "middling"
BAND_LOW = "low"


def band(
    probability: float,
    *,
    decisive: float = BAND_DECISIVE_DEFAULT,
    floor: float = BAND_FLOOR_DEFAULT,
) -> str:
    """Label one probability: high (>= decisive), middling (>= floor), low.

    The labels follow noul semantics: high means likely, low means unlikely,
    middling means genuinely uncertain. ``probability`` is clamped to [0, 1];
    callers pass already-rounded judge scores when they round elsewhere.
    """
    value = min(1.0, max(0.0, float(probability)))
    if value >= decisive:
        return BAND_HIGH
    if value >= floor:
        return BAND_MIDDLING
    return BAND_LOW
