"""Statistical trend detection, used when no approved policy profile exists.

This is NOT an excursion rule. It compares a probe's recent decision-grade readings with that
same probe's own baseline, without any absolute temperature limit. A detected trend can only
suggest a human inspection: it never sets limits, asserts an excursion, holds stock or escalates.

Detector sensitivity (not clinical values):
  * baseline = first BASELINE_POINTS decision-grade readings of the probe;
  * noise    = max(population std-dev of the baseline, NOISE_FLOOR_C);
  * signal   = the last RISE_POINTS readings increase strictly AND the latest reading is more than
               SIGMA x noise above the baseline mean.
"""

from __future__ import annotations

from statistics import fmean, pstdev
from typing import Any

BASELINE_POINTS = 4
RISE_POINTS = 4
SIGMA = 5.0
NOISE_FLOOR_C = 0.1


def detect_rising_trend(series: list[tuple[str, float, str]]) -> dict[str, Any] | None:
    """`series` holds (iso_ts, value_c, reading_id) for ONE probe, in time order."""
    if len(series) < BASELINE_POINTS + RISE_POINTS - 1:
        return None
    baseline = [v for _, v, _ in series[:BASELINE_POINTS]]
    mean = fmean(baseline)
    noise = max(pstdev(baseline), NOISE_FLOOR_C)
    tail = series[-RISE_POINTS:]
    values = [v for _, v, _ in tail]
    rising = all(b > a for a, b in zip(values, values[1:]))
    deviation = values[-1] - mean
    if not (rising and deviation > SIGMA * noise):
        return None
    return {
        "kind": "rising_trend",
        "is_excursion": False,
        "meaning": "Statistical signal relative to this probe's own baseline. Not an excursion; no limits applied. "
                   "It can only suggest an inspection.",
        "baseline_mean_c": round(mean, 2),
        "baseline_noise_c": round(noise, 3),
        "latest_c": round(values[-1], 2),
        "deviation_c": round(deviation, 2),
        "deviation_in_noise_units": round(deviation / noise, 1),
        "window": {"from": tail[0][0], "to": tail[-1][0]},
        "reading_ids": [rid for _, _, rid in tail],
        "detector": {"baseline_points": BASELINE_POINTS, "rise_points": RISE_POINTS, "sigma": SIGMA,
                     "noise_floor_c": NOISE_FLOOR_C, "note": "detector sensitivity, not a clinical or policy threshold"},
    }
