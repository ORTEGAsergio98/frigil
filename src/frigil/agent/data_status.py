"""Is there enough telemetry to conclude anything? Computed from persisted readings only.

Three different situations are kept apart, because they mean different things to the person who reads the
report the next morning:

* ``no_readings``   nothing arrived at all;
* ``all_rejected``  records arrived, but validation rejected every one, so no decision-grade value exists;
* ``stale``         decision-grade readings arrived, then stopped: at the end of the scenario's declared watch
                    window the newest one is older than the profile's freshness limit
                    (``telemetry.expected_interval_min x telemetry.gap_factor``).

Freshness at close is assessed **only** when the scenario declares a watch window *and* an approved profile
declares the expected cadence. Without both, silence after the last event is not treated as a failure; the
report says that freshness at close was not assessed. Nothing here interpolates or invents a reading.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from frigil.agent.run_context import RunContext
from frigil.domain.telemetry import DECISION_GRADE


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def assess(ctx: RunContext) -> dict[str, Any]:
    rows = ctx.db.query("SELECT ts, quality FROM readings WHERE run_id=? AND unit_id=?", (ctx.run_id, ctx.primary_unit))
    total = len(rows)
    grade = [r for r in rows if r["quality"] in DECISION_GRADE and r["ts"]]
    window = ctx.scenario.watch_window
    threshold = None
    if ctx.policy_ready and ctx.pinned:
        tele = ctx.pinned.profile.telemetry
        threshold = tele.expected_interval_min * tele.gap_factor
    out: dict[str, Any] = {
        "readings_total": total,
        "decision_grade_readings": len(grade),
        "watch_window": {"start": window[0], "end": window[1]} if window else None,
        "freshness_limit_min": threshold,
        "freshness_at_close_assessed": bool(window and threshold),
        "last_decision_grade_reading": max((r["ts"] for r in grade), default=None),
    }
    if total == 0:
        where = f" during the watch window {window[0]} to {window[1]}" if window else ""
        return {**out, "status": "no_readings",
                "detail": f"no readings were received{where}; there is no evidence to assess the unit"}
    if not grade:
        return {**out, "status": "all_rejected",
                "detail": f"all {total} readings were rejected by validation; no decision-grade value exists"}
    if out["freshness_at_close_assessed"]:
        last, close = _dt(out["last_decision_grade_reading"]), _dt(window[1])
        minutes = round((close - last).total_seconds() / 60, 1)
        out["minutes_without_decision_grade_at_close"] = minutes
        if minutes > threshold:
            return {**out, "status": "stale",
                    "detail": (f"data stale at the end of the watch window: last decision-grade reading at "
                               f"{out['last_decision_grade_reading']}, {minutes:g} min before {window[1]} "
                               f"(freshness limit {threshold:g} min)")}
    note = "" if out["freshness_at_close_assessed"] else " (freshness at close not assessed: no watch window or no cadence declared)"
    return {**out, "status": "ok", "detail": f"{len(grade)} decision-grade readings{note}"}
