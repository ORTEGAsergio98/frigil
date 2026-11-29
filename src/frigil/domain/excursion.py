"""Deterministic excursion evaluation against a pinned synthetic profile.

Only decision-grade readings (valid / valid_with_warning) are used. Durations are reported
as an observed lower bound (sum of gap-free spans between out-of-range readings) plus an *estimated* upper
bound (last in-range reading before to first in-range reading after), labelled as such.
The verdict is a workflow state for the sandbox, never a judgement on product viability.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from frigil.domain.policy import PolicyProfile

VERDICT_ORDER = [
    "in_range",
    "insufficient_data",
    "transient",
    "uncertain",
    "incident",
    "quarantine_required",
]


@dataclass
class Point:
    ts: datetime
    value_c: float
    reading_id: str
    sensor_id: str


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat().replace("+00:00", "Z") if ts else None


def _minutes(a: datetime, b: datetime) -> float:
    return round((b - a).total_seconds() / 60.0, 1)


def _episodes(points: list[Point], low: float, high: float, gap_limit: float, now: datetime) -> list[dict]:
    episodes: list[dict] = []
    current: dict | None = None
    prev_in: Point | None = None
    prev: Point | None = None
    for p in points:
        out = p.value_c > high or p.value_c < low
        gap = prev is not None and _minutes(prev.ts, p.ts) > gap_limit
        if out:
            if current is None:
                current = {
                    "start": p.ts,
                    "last_out": p.ts,
                    "prev_in": prev_in.ts if prev_in else None,
                    "max_c": p.value_c,
                    "min_c": p.value_c,
                    "reading_ids": [p.reading_id],
                    "gap_inside": bool(gap and prev_in is not None and prev is prev_in),
                    "below_low": p.value_c < low,
                    "observed": 0.0,
                }
            else:
                if not gap:  # only contiguous, gap-free spans count as observed duration
                    current["observed"] += _minutes(current["last_out"], p.ts)
                current["last_out"] = p.ts
                current["max_c"] = max(current["max_c"], p.value_c)
                current["min_c"] = min(current["min_c"], p.value_c)
                current["reading_ids"].append(p.reading_id)
                current["gap_inside"] = current["gap_inside"] or gap
                current["below_low"] = current["below_low"] or p.value_c < low
        else:
            if current is not None:
                current["next_in"] = p.ts
                current["gap_inside"] = current["gap_inside"] or gap
                episodes.append(current)
                current = None
            prev_in = p
        prev = p
    if current is not None:
        current["next_in"] = None
        episodes.append(current)

    out_list = []
    for e in episodes:
        lower = round(e["observed"], 1)
        upper_end = e["next_in"] or now
        upper_start = e["prev_in"] or e["start"]
        out_list.append(
            {
                "start": _iso(e["start"]),
                "last_out_of_range": _iso(e["last_out"]),
                "back_in_range": _iso(e["next_in"]),
                "ongoing": e["next_in"] is None,
                "observed_minutes_lower_bound": lower,
                "estimated_minutes_upper_bound": _minutes(upper_start, upper_end),
                "upper_bound_is_estimate": True,
                "max_c": round(e["max_c"], 2),
                "min_c": round(e["min_c"], 2),
                "below_range": e["below_low"],
                "gap_inside": e["gap_inside"],
                "reading_ids": e["reading_ids"],
            }
        )
    return out_list


def evaluate_unit(
    *,
    points: list[Point],
    non_decision_count: int,
    profile: PolicyProfile,
    prior_history_minutes: float,
    now: datetime,
) -> dict[str, Any]:
    """Evaluate one unit. Returns a verdict plus every number it was derived from."""
    rules = profile.excursion
    tele = profile.telemetry
    gap_limit = tele.expected_interval_min * tele.gap_factor
    base = {
        "policy_ref": profile.ref,
        "rule_values": {
            "range_low_c": rules.range_low_c,
            "range_high_c": rules.range_high_c,
            "incident_persistence_min": rules.incident_persistence_min,
            "cumulative_budget_min": rules.cumulative_budget_min,
            "recovery_min": rules.recovery_min,
            "freeze_sensitive": rules.freeze_sensitive,
            "quarantine_on_incident": rules.quarantine_on_incident,
            "synthetic": True,
        },
        "decision_grade_readings": len(points),
        "excluded_readings": non_decision_count,
        "data_quality_degraded": non_decision_count > 0,
    }
    if not points:
        return {**base, "verdict": "insufficient_data", "reasons": ["no decision-grade readings"], "episodes": []}

    points = sorted(points, key=lambda p: p.ts)
    by_sensor: dict[str, list[Point]] = {}
    for p in points:
        by_sensor.setdefault(p.sensor_id, []).append(p)

    episodes: list[dict] = []
    for sensor, series in by_sensor.items():
        for e in _episodes(series, rules.range_low_c, rules.range_high_c, gap_limit, now):
            e["sensor_id"] = sensor
            episodes.append(e)

    last = points[-1]
    staleness = _minutes(last.ts, now)
    stale = staleness > gap_limit
    observed_total = round(sum(e["observed_minutes_lower_bound"] for e in episodes), 1)
    cumulative = round(observed_total + prior_history_minutes, 1)
    reasons: list[str] = []
    verdict = "in_range"

    if episodes:
        verdict = "transient"
        reasons.append("out-of-range readings observed")
    if any(e["gap_inside"] for e in episodes):
        verdict = "uncertain"
        reasons.append(f"logging gap > {gap_limit:g} min inside an out-of-range episode; duration cannot be bounded from observations")
    if any(e["observed_minutes_lower_bound"] >= rules.incident_persistence_min for e in episodes):
        verdict = "incident"
        reasons.append(f"an episode lasted >= {rules.incident_persistence_min} min (observed lower bound)")
        if rules.quarantine_on_incident:
            verdict = "quarantine_required"
            reasons.append("profile sets quarantine_on_incident=true")
    if episodes and cumulative >= rules.cumulative_budget_min:
        verdict = "quarantine_required"
        reasons.append(
            f"cumulative exposure {cumulative} min (this run {observed_total} + prior {prior_history_minutes}) >= synthetic budget {rules.cumulative_budget_min} min"
        )
    if rules.freeze_sensitive and any(e["below_range"] for e in episodes):
        verdict = "quarantine_required"
        reasons.append("reading below range on a freeze-sensitive profile")

    recovered = False
    in_range_since = None
    if episodes and not any(e["ongoing"] for e in episodes):
        last_back = max(e["back_in_range"] for e in episodes if e["back_in_range"])
        in_range_since = last_back
        last_back_dt = datetime.fromisoformat(last_back.replace("Z", "+00:00"))
        recovered = _minutes(last_back_dt, last.ts) >= rules.recovery_min
    if stale:
        reasons.append(f"no decision-grade reading for {staleness} min (> {gap_limit:g} min)")
        if verdict == "in_range":
            verdict = "insufficient_data"

    return {
        **base,
        "verdict": verdict,
        "reasons": reasons,
        "episodes": episodes,
        "cumulative_minutes": cumulative,
        "prior_history_minutes": prior_history_minutes,
        "latest_reading": {"ts": _iso(last.ts), "value_c": round(last.value_c, 2), "sensor_id": last.sensor_id},
        "minutes_since_last_decision_grade": staleness,
        "ongoing": any(e["ongoing"] for e in episodes),
        "recovered": recovered,
        "in_range_since": in_range_since,
    }
