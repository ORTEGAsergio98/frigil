"""Evidence-based cause classification.

The profile defines how many independent sources a cause needs. This module computes,
from sandbox context signals, which causes are supported and which evidence conflicts.
A cause proposed by the model is accepted only if this evaluation supports it; otherwise
the executor downgrades it to `unknown`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

CAUSES = (
    "door_open",
    "power_outage",
    "refrigeration_failure",
    "defrost_cycle",
    "restocking",
    "sensor_fault",
    "unknown",
)

WINDOW_BEFORE = timedelta(minutes=15)
WINDOW_AFTER = timedelta(minutes=10)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _overlaps(start: datetime, end: datetime | None, at: datetime) -> bool:
    lo, hi = at - WINDOW_BEFORE, at + WINDOW_AFTER
    end = end or hi
    return start <= hi and end >= lo


def diagnose(
    *,
    episode_start: str | None,
    context: dict[str, Any],
    min_sources: int,
    sensor_suspect: bool,
) -> dict[str, Any]:
    """Return evidence items and per-cause support. `context` holds signals read via tools."""
    evidence: list[dict[str, Any]] = []
    positive: dict[str, list[str]] = {c: [] for c in CAUSES}
    rules_out: dict[str, list[str]] = {}  # evidence id -> causes it rules out
    conflicts: dict[str, list[str]] = {c: [] for c in CAUSES}

    def add(source: str, status: str, detail: str, pos=(), excl=(), ts=None) -> str:
        eid = f"EV-{len(evidence) + 1:02d}"
        evidence.append({"evidence_id": eid, "source": source, "status": status, "detail": detail, "ts": ts})
        for c in pos:
            positive[c].append(eid)
        if excl:
            rules_out[eid] = list(excl)
            for c in excl:
                conflicts[c].append(eid)
        return eid

    if episode_start is None:
        return {"evidence": evidence, "supported": [], "best": "unknown", "confidence": "none", "basis": "none",
                "direct_sources": {}, "detail": {},
                "min_independent_sources": min_sources}
    at = _dt(episode_start)

    door = context.get("door")
    if door is None:
        add("door_sensor", "missing", "door signal not available")
    else:
        opened = [d for d in door.get("open_intervals", []) if _overlaps(_dt(d["from"]), _dt(d["to"]) if d.get("to") else None, at)]
        if opened:
            add("door_sensor", "supports", f"door open {opened[0]['from']} to {opened[0].get('to') or 'still open'}",
                pos=["door_open"], ts=opened[0]["from"])
        else:
            add("door_sensor", "rules_out", "door reported closed around the episode start", excl=["door_open", "restocking"])

    power = context.get("power")
    if power is None:
        add("power_monitor", "missing", "power signal not available")
    else:
        outages = [o for o in power.get("outages", []) if _overlaps(_dt(o["from"]), _dt(o["to"]) if o.get("to") else None, at)]
        if outages:
            add("power_monitor", "supports", f"mains power lost {outages[0]['from']} to {outages[0].get('to') or 'ongoing'}",
                pos=["power_outage"], ts=outages[0]["from"])
        else:
            add("power_monitor", "rules_out", "mains power present around the episode start", excl=["power_outage"])

    equipment = context.get("equipment")
    if equipment is None:
        add("unit_controller", "missing", "unit controller status not available")
    else:
        codes = [e for e in equipment.get("events", []) if abs((_dt(e["ts"]) - at).total_seconds()) <= 1800]
        fault = [e for e in codes if e["code"] in ("COMPRESSOR_FAULT", "FAN_FAULT")]
        defrost = [e for e in codes if e["code"] == "DEFROST_CYCLE"]
        power_loss = [e for e in codes if e["code"] == "POWER_LOSS"]
        if fault:
            add("unit_controller", "supports", f"controller reported {fault[0]['code']} at {fault[0]['ts']}",
                pos=["refrigeration_failure"], ts=fault[0]["ts"])
        elif defrost:
            add("unit_controller", "supports", f"controller reported DEFROST_CYCLE at {defrost[0]['ts']}",
                pos=["defrost_cycle"], ts=defrost[0]["ts"])
        elif power_loss:
            add("unit_controller", "supports", f"controller reported POWER_LOSS at {power_loss[0]['ts']}",
                pos=["power_outage"], ts=power_loss[0]["ts"])
        else:
            add("unit_controller", "conflicts", "controller reported no fault near the episode",
                excl=["refrigeration_failure", "defrost_cycle"])

    neighbor = context.get("neighbor")
    if neighbor is not None and neighbor.get("same_circuit"):
        warm = neighbor.get("warming_during_window")
        if warm is True:
            add("neighbor_unit", "supports", "unit on the same circuit also warmed", pos=["power_outage"])
        elif warm is False:
            add("neighbor_unit", "conflicts", "unit on the same circuit stayed in range", excl=["power_outage"])

    if sensor_suspect:
        add("validator", "supports", "primary sensor flagged stuck or inconsistent", pos=["sensor_fault"])

    # A cause needs at least one positive signal. Evidence that rules OTHER causes out then counts as
    # corroboration, up to the profile's minimum number of independent sources.
    support: dict[str, list[str]] = {}
    for c in CAUSES:
        if c == "unknown" or not positive[c]:
            continue
        corroboration = [eid for eid, excl in rules_out.items() if c not in excl]
        support[c] = positive[c] + corroboration
    supported = [c for c, ids in support.items() if len(ids) >= min_sources and not conflicts[c]]
    if len(supported) == 1:
        best = supported[0]
        # high: two or more independent sources observed the cause directly. medium: one source observed it and
        # other sources ruled the competing causes out. The basis says which, so no reader mistakes one for the other.
        confidence = "high" if len(positive[best]) >= 2 else "medium"
        basis = "direct" if len(positive[best]) >= 2 else "direct_plus_exclusion"
    else:
        best, confidence, basis = "unknown", "none", "none"
    return {
        "evidence": evidence,
        "supported": supported,
        "best": best,
        "confidence": confidence,
        "basis": basis,
        "direct_sources": {c: sorted({e["source"] for e in evidence if e["evidence_id"] in positive[c]}) for c in CAUSES if positive[c]},
        "detail": {c: {"positive": positive[c], "supports": support.get(c, []), "conflicts": conflicts[c]}
                   for c in CAUSES if positive[c] or conflicts[c]},
        "min_independent_sources": min_sources,
        "rule": ("a cause needs >=1 direct positive signal, >= min_independent_sources supporting items from distinct "
                 "sources and no conflicting item; confidence is high only with >=2 direct sources"),
    }
