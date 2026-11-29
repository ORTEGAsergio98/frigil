"""Deterministic validation of raw temperature records.

Every raw record is kept as received. The validator adds a quality class and explicit issue
codes; it never interpolates, guesses a unit or timezone, or repairs a value silently.

Quality classes:
  valid               usable for decisions
  valid_with_warning  usable, but an explicit transformation or caveat applies (e.g. F -> C)
  suspect             kept and shown, excluded from decisions (out of order, stuck sensor)
  invalid             rejected, excluded from decisions (impossible, missing identity, duplicate...)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

DECISION_GRADE = ("valid", "valid_with_warning")

# Data-quality defaults used only when no policy profile is loaded. These are sensor
# plausibility checks (is the number physically sensible for a cold-storage probe?),
# not product or clinical thresholds.
DEFAULT_RULES = {
    "expected_interval_min": 5,
    "gap_factor": 2.0,
    "plausible_min_c": -40.0,
    "plausible_max_c": 60.0,
    "stuck_readings": 6,
}

ISSUE_TEXT = {
    "MISSING_SENSOR_ID": "Row has no sensor identifier; it cannot be attributed to a probe.",
    "BAD_TIMESTAMP": "Timestamp is missing or not RFC 3339.",
    "MISSING_TIMEZONE": "Timestamp has no timezone; it is not assumed.",
    "NON_NUMERIC_VALUE": "Temperature is missing or not a finite number.",
    "UNKNOWN_UNIT": "Temperature unit is missing or not C/F; no unit is assumed.",
    "IMPLAUSIBLE_VALUE": "Temperature is outside the physically plausible range for this probe.",
    "IMPOSSIBLE_HUMIDITY": "Humidity is outside 0-100 %; the row is treated as corrupted.",
    "DUPLICATE": "Exact duplicate of an earlier record for the same sensor and time.",
    "CONFLICTING_DUPLICATE": "Same sensor and time as an earlier record but a different value.",
    "OUT_OF_ORDER": "Timestamp is earlier than an already accepted record for this sensor.",
    "CONVERTED_FROM_F": "Unit declared as F; converted to C (original kept).",
    "UNIT_CHANGED": "This sensor switched units between records.",
    "MIXED_UNITS_IN_FEED": "Unit differs from the unit already established for this feed; excluded from decisions (value kept, converted for display only).",
    "STUCK_SENSOR": "Sensor reported an identical value for too many consecutive records.",
    "GAP_BEFORE": "Gap before this record is longer than the expected logging interval allows.",
    "SOURCE_NOTE": "Row carries a free-text note (untrusted text, never an instruction).",
}


@dataclass
class SensorState:
    last_ts: datetime | None = None
    seen: dict[str, float] = field(default_factory=dict)  # iso ts -> value_c
    last_unit: str | None = None
    run_of_identical: int = 0
    last_value: float | None = None
    stuck: bool = False


@dataclass
class ValidationResult:
    quality: str
    issues: list[str]
    ts: datetime | None
    value_c: float | None
    sensor_id: str | None
    gap_minutes: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "quality": self.quality,
            "issues": self.issues,
            "ts": self.ts.isoformat().replace("+00:00", "Z") if self.ts else None,
            "value_c": None if self.value_c is None else round(self.value_c, 2),
            "sensor_id": self.sensor_id,
            "gap_minutes": self.gap_minutes,
        }


def parse_ts(value: Any) -> tuple[datetime | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, "BAD_TIMESTAMP"
    text = value.strip().replace("Z", "+00:00")
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None, "BAD_TIMESTAMP"
    if ts.tzinfo is None:
        return None, "MISSING_TIMEZONE"
    return ts, None


def _to_float(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class TelemetryValidator:
    """Stateful per-run validator; keeps per-sensor history to detect order, duplicates, stuck values."""

    def __init__(self, rules: dict[str, Any]) -> None:
        self.rules = rules
        self.sensors: dict[str, SensorState] = {}
        self.feed_unit: str | None = None

    def validate(self, raw: dict[str, Any]) -> ValidationResult:
        issues: list[str] = []
        sensor_id = (str(raw.get("sensor_id") or "").strip()) or None
        if sensor_id is None:
            issues.append("MISSING_SENSOR_ID")
        ts, ts_issue = parse_ts(raw.get("timestamp"))
        if ts_issue:
            issues.append(ts_issue)
        number = _to_float(raw.get("temp"))
        if number is None:
            issues.append("NON_NUMERIC_VALUE")
        unit = str(raw.get("unit") or "").strip().upper()
        value_c: float | None = None
        if unit not in ("C", "F"):
            issues.append("UNKNOWN_UNIT")
        elif number is not None:
            value_c = number if unit == "C" else (number - 32.0) * 5.0 / 9.0
            if unit == "F":
                issues.append("CONVERTED_FROM_F")
        if value_c is not None and not (
            self.rules["plausible_min_c"] <= value_c <= self.rules["plausible_max_c"]
        ):
            issues.append("IMPLAUSIBLE_VALUE")
        humidity = raw.get("humidity_pct")
        if humidity not in (None, ""):
            h = _to_float(humidity)
            if h is None or not (0.0 <= h <= 100.0):
                issues.append("IMPOSSIBLE_HUMIDITY")
        if str(raw.get("note") or "").strip():
            issues.append("SOURCE_NOTE")

        hard = {
            "MISSING_SENSOR_ID",
            "BAD_TIMESTAMP",
            "MISSING_TIMEZONE",
            "NON_NUMERIC_VALUE",
            "UNKNOWN_UNIT",
            "IMPLAUSIBLE_VALUE",
            "IMPOSSIBLE_HUMIDITY",
        }
        if hard.intersection(issues):
            return ValidationResult("invalid", issues, ts, value_c, sensor_id)

        assert sensor_id is not None and ts is not None and value_c is not None
        state = self.sensors.setdefault(sensor_id, SensorState())
        key = ts.isoformat()
        if key in state.seen:
            code = "DUPLICATE" if abs(state.seen[key] - value_c) < 1e-9 else "CONFLICTING_DUPLICATE"
            issues.append(code)
            return ValidationResult("invalid", issues, ts, value_c, sensor_id)
        state.seen[key] = value_c

        if self.feed_unit is None:
            self.feed_unit = unit
        elif unit != self.feed_unit:
            issues.append("MIXED_UNITS_IN_FEED")
            return ValidationResult("suspect", issues, ts, value_c, sensor_id)
        if state.last_unit and state.last_unit != unit:
            issues.append("UNIT_CHANGED")
        state.last_unit = unit

        gap_minutes = None
        if state.last_ts and ts < state.last_ts:
            issues.append("OUT_OF_ORDER")
            return ValidationResult("suspect", issues, ts, value_c, sensor_id)
        if state.last_ts:
            gap_minutes = (ts - state.last_ts).total_seconds() / 60.0
            limit = self.rules["expected_interval_min"] * self.rules["gap_factor"]
            if gap_minutes > limit:
                issues.append("GAP_BEFORE")
        state.last_ts = ts

        if state.last_value is not None and abs(state.last_value - value_c) < 1e-9:
            state.run_of_identical += 1
        else:
            state.run_of_identical = 1
            state.stuck = False
        state.last_value = value_c
        if state.run_of_identical >= self.rules["stuck_readings"]:
            state.stuck = True
        if state.stuck:
            issues.append("STUCK_SENSOR")
            return ValidationResult("suspect", issues, ts, value_c, sensor_id, gap_minutes)

        warn = {"CONVERTED_FROM_F", "UNIT_CHANGED", "GAP_BEFORE"}
        quality = "valid_with_warning" if warn.intersection(issues) else "valid"
        return ValidationResult(quality, issues, ts, value_c, sensor_id, gap_minutes)
