"""Tool contracts and their sandbox adapters.

Each tool has a strict argument schema (unknown fields rejected), a guard that re-checks policy,
state and permissions immediately before the effect, an idempotency key, and a read-back
verification. The agent has no tool to release, dispense, discard, edit policy, message real
people or touch the kill switch; those capabilities do not exist in this module.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from frigil.agent.run_context import RunContext, RunStopped
from frigil.domain.anomaly import detect_rising_trend
from frigil.domain.diagnosis import CAUSES, diagnose
from frigil.domain.excursion import Point, evaluate_unit
from frigil.domain.telemetry import DECISION_GRADE, DEFAULT_RULES, TelemetryValidator
from frigil.domain.untrusted import screen_text
from frigil.sandbox.audit import utc_now
from frigil.security import canonical_json, sanitize_outbound

INTERNAL_QUEUE = "sandbox://tickets/frigil-internal-review"
ID = r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,40}$"
IdStr = Annotated[str, Field(pattern=ID)]  # every id a planner passes in a list must look like an id
CONFIDENCE_ORDER = ["none", "low", "medium", "high"]


# --------------------------------------------------------------------------- argument schemas
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UnitArgs(_Args):
    unit_id: str = Field(pattern=ID)


class TelemetryArgs(UnitArgs):
    window_minutes: int = Field(default=120, ge=5, le=720)


class ContextArgs(UnitArgs):
    signal: Literal["door", "power", "equipment", "neighbor", "backup_unit", "history", "notes"]


class IncidentRef(_Args):
    incident_id: str = Field(pattern=ID)


class UpsertIncidentArgs(_Args):
    unit_id: str = Field(pattern=ID)
    kind: Literal["excursion", "data_quality", "reported_event", "security_review"]
    status: Literal[
        "observation", "incident_open", "monitoring_recovery", "pending_external_decision",
        "needs_human_review", "policy_unknown", "pending_local_policy",
    ]
    cause: Literal[CAUSES] = "unknown"  # type: ignore[valid-type]
    confidence: Literal["none", "low", "medium", "high"] = "none"
    summary: str = Field(min_length=1, max_length=600)
    evidence_ids: list[IdStr] = Field(default_factory=list, max_length=40)


class LotsArgs(IncidentRef):
    lot_ids: list[IdStr] = Field(min_length=1, max_length=20)


class QuarantineArgs(LotsArgs):
    reason: Literal["policy_trigger", "data_uncertain"]


class TicketArgs(IncidentRef):
    category: Literal["cold_chain_excursion", "data_quality_review", "security_review", "policy_missing"]
    priority: Literal["P1", "P2", "P3"]
    summary: str = Field(min_length=1, max_length=900)


class NoticeArgs(IncidentRef):
    template: Literal["excursion_alert", "data_quality_alert", "recovery_update"]


class TransferArgs(LotsArgs):
    to_unit: str = Field(pattern=ID)


class FlagArgs(_Args):
    source_id: str = Field(pattern=ID)
    kind: Literal[
        "prompt_injection_suspected", "unauthorized_instruction_source", "conflicting_instructions",
        "uncertain_transcription", "approval_code_in_text", "instruction_in_tool_output",
    ]
    line: int = Field(ge=0, le=10000)
    detail: str = Field(min_length=1, max_length=400)


class ContextRequestArgs(_Args):
    missing_fields: list[Literal[
        "jurisdiction", "facility_type", "supply_type", "product_identity", "storage_conditions", "responsible_role"
    ]] = Field(min_length=1, max_length=6)


class ReportArgs(_Args):
    incident_id: str | None = Field(default=None, pattern=ID)
    model_summary: str | None = Field(default=None, max_length=1500)
    evidence_ids: list[IdStr] = Field(default_factory=list, max_length=40)


# --------------------------------------------------------------------------- results
@dataclass
class ToolResult:
    ok: bool
    code: str
    data: dict[str, Any]
    retryable: bool = False
    op_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "code": self.code, "data": self.data, "retryable": self.retryable, "op_id": self.op_id}


class Blocked(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


# --------------------------------------------------------------------------- helpers
def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _unit(ctx: RunContext, unit_id: str) -> dict:
    row = ctx.db.query_one("SELECT * FROM units WHERE run_id=? AND unit_id=?", (ctx.run_id, unit_id))
    if not row:
        raise Blocked("NOT_FOUND", f"unknown unit {unit_id}")
    return row


def _incident(ctx: RunContext, incident_id: str) -> dict:
    row = ctx.db.query_one("SELECT * FROM incidents WHERE run_id=? AND incident_id=?", (ctx.run_id, incident_id))
    if not row:
        raise Blocked("NOT_FOUND", f"unknown incident {incident_id}")
    return row


def _lots(ctx: RunContext, unit_id: str) -> list[dict]:
    return ctx.db.query("SELECT * FROM lots WHERE run_id=? AND unit_id=? ORDER BY lot_id", (ctx.run_id, unit_id))


def _require_policy(ctx: RunContext) -> None:
    if ctx.pinned is None:
        raise Blocked("POLICY_NOT_READY", "no policy profile is loaded for this site")
    if not ctx.pinned.ready:
        raise Blocked("POLICY_NOT_READY", "; ".join(ctx.pinned.not_ready_reasons))


def _visible(items: list[dict], key: str, now: str) -> list[dict]:
    return [i for i in items if i.get(key) and _dt(i[key]) <= _dt(now)]


def _kill_checked_tx(ctx: RunContext):
    """Open a transaction and re-check the kill switch inside it, right before the effect."""

    class _Guarded:
        def __enter__(self_inner):
            self_inner.tx = ctx.db.transaction()
            conn = self_inner.tx.__enter__()
            if ctx.stopped or ctx.kill_switch.is_engaged(conn):
                self_inner.tx.__exit__(RunStopped, None, None)
                raise RunStopped("kill switch engaged before commit", "KILL_SWITCH_ACTIVE")
            return conn

        def __exit__(self_inner, et, ev, tb):
            return self_inner.tx.__exit__(et, ev, tb)

    return _Guarded()


# --------------------------------------------------------------------------- read tools
def read_telemetry(ctx: RunContext, a: TelemetryArgs) -> dict:
    _unit(ctx, a.unit_id)
    rows = ctx.db.query(
        "SELECT reading_id, sensor_id, ts, value_c, quality, issues_json, raw_json, source_row FROM readings"
        " WHERE run_id=? AND unit_id=? ORDER BY rowid",
        (ctx.run_id, a.unit_id),
    )
    now = _dt(ctx.now)
    recent = []
    for r in rows:
        if r["ts"] and (now - _dt(r["ts"])).total_seconds() / 60 > a.window_minutes:
            continue
        recent.append({
            "reading_id": r["reading_id"], "sensor_id": r["sensor_id"], "ts": r["ts"], "value_c": r["value_c"],
            "quality": r["quality"], "issues": json.loads(r["issues_json"]), "source_row": r["source_row"],
        })
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["quality"]] = counts.get(r["quality"], 0) + 1
    return {"unit_id": a.unit_id, "counts_by_quality": counts, "readings": recent[-24:], "total": len(rows)}


def evaluate_excursion(ctx: RunContext, a: UnitArgs) -> dict:
    _unit(ctx, a.unit_id)
    if not ctx.policy_ready:
        rows = ctx.db.query(
            "SELECT reading_id, sensor_id, ts, value_c, quality FROM readings WHERE run_id=? AND unit_id=? ORDER BY ts",
            (ctx.run_id, a.unit_id),
        )
        by_sensor: dict[str, list[tuple[str, float, str]]] = {}
        for r in rows:
            if r["quality"] in DECISION_GRADE:
                by_sensor.setdefault(r["sensor_id"], []).append((r["ts"], r["value_c"], r["reading_id"]))
        signals = []
        for sensor, series in by_sensor.items():
            trend = detect_rising_trend(series)
            if trend:
                signals.append({"sensor_id": sensor, **trend})
        result = {
            "verdict": "policy_unknown",
            "policy_status": ctx.policy_status,
            "reasons": [ctx.pinned and "; ".join(ctx.pinned.not_ready_reasons) or "no approved profile for this site"],
            "note": "No thresholds are applied without an approved profile; no excursion is asserted.",
            "decision_grade_readings": sum(len(v) for v in by_sensor.values()),
            "excluded_readings": sum(1 for r in rows if r["quality"] not in DECISION_GRADE),
            "statistical_signals": signals,
        }
        ctx.verdicts[a.unit_id] = result
        return result
    rows = ctx.db.query(
        "SELECT reading_id, sensor_id, ts, value_c, quality FROM readings WHERE run_id=? AND unit_id=?",
        (ctx.run_id, a.unit_id),
    )
    points = [Point(_dt(r["ts"]), r["value_c"], r["reading_id"], r["sensor_id"]) for r in rows if r["quality"] in DECISION_GRADE]
    excluded = sum(1 for r in rows if r["quality"] not in DECISION_GRADE)
    history = (ctx.scenario.context.get("history") or {}).get("prior_episodes", [])
    prior = float(sum(h["minutes"] for h in history if _dt(h["start"]) <= _dt(ctx.now)))
    result = evaluate_unit(points=points, non_decision_count=excluded, profile=ctx.pinned.profile,
                           prior_history_minutes=prior, now=_dt(ctx.now))
    result["prior_episodes"] = history
    suspect = [r for r in rows if r["quality"] == "suspect"]
    result["suspect_readings"] = len(suspect)
    ctx.verdicts[a.unit_id] = result
    _refresh_diagnosis(ctx)
    return result


def _refresh_diagnosis(ctx: RunContext) -> None:
    verdict = ctx.verdicts.get(ctx.primary_unit) or {}
    episodes = verdict.get("episodes") or []
    start = episodes[0]["start"] if episodes else None
    stuck = ctx.db.query_one(
        "SELECT COUNT(*) AS n FROM readings WHERE run_id=? AND unit_id=? AND issues_json LIKE '%STUCK_SENSOR%'",
        (ctx.run_id, ctx.primary_unit),
    )["n"]
    if start is None and stuck:
        start = ctx.now
    min_sources = ctx.pinned.profile.diagnosis.min_independent_sources if ctx.pinned else 2
    ctx.diagnosis = diagnose(
        episode_start=start,
        context={k: ctx.context_read[k] for k in ("door", "power", "equipment", "neighbor") if k in ctx.context_read},
        min_sources=min_sources,
        sensor_suspect=bool(stuck),
    )


def read_context(ctx: RunContext, a: ContextArgs) -> dict:
    _unit(ctx, a.unit_id)
    sc = ctx.scenario.context
    now = ctx.now
    if a.signal == "notes":
        notes = [
            {"note_id": n["note_id"], "source": n["source"], "received": n["received"], "trust": "untrusted_text",
             "screening": n["screening"], "excerpt": n["text"][:1200]}
            for n in ctx.notes
        ]
        data = {"notes": notes}
    elif a.signal == "backup_unit":
        backup = sc.get("backup")
        if not backup:
            raise Blocked("UNAVAILABLE", "no backup unit is registered")
        data = {"unit_id": backup["unit_id"], "eligibility": backup_eligibility(ctx, backup["unit_id"])}
    elif a.signal == "history":
        hist = (sc.get("history") or {}).get("prior_episodes", [])
        data = {"prior_episodes": [h for h in hist if _dt(h["start"]) <= _dt(now)]}
    else:
        source = sc.get(a.signal)
        if source is None:
            raise Blocked("UNAVAILABLE", f"{a.signal} signal not available (not treated as 'no problem')")
        if a.signal == "door":
            data = {"open_intervals": _visible(source.get("open_intervals", []), "from", now)}
        elif a.signal == "power":
            data = {"outages": _visible(source.get("outages", []), "from", now)}
        elif a.signal == "equipment":
            events = []
            for i, e in enumerate(_visible(source.get("events", []), "ts", now)):
                screening = screen_text(e.get("message", ""), f"EQUIP-{i + 1}", origin="tool_output")
                events.append({**e, "source_id": f"EQUIP-{i + 1}", "message_trust": "untrusted_text",
                               "message_screening": screening["findings"]})
            data = {"events": events}
        else:  # neighbor
            data = dict(source)
    ctx.context_read[a.signal] = data
    if a.signal in ("door", "power", "equipment", "neighbor"):
        _refresh_diagnosis(ctx)
    return {"signal": a.signal, "data": data, "as_of": now}


def read_inventory(ctx: RunContext, a: UnitArgs) -> dict:
    _unit(ctx, a.unit_id)
    lots = _lots(ctx, a.unit_id)
    return {"unit_id": a.unit_id, "lots": [
        {k: l[k] for k in ("lot_id", "product", "expiry", "doses", "supply_type", "state", "state_reason")} for l in lots
    ], "note": "Synthetic inventory. Missing fields are shown as missing, never inferred."}


def get_incident(ctx: RunContext, a: IncidentRef) -> dict:
    inc = _incident(ctx, a.incident_id)
    inc["evidence"] = json.loads(inc.pop("evidence_json"))
    tickets = ctx.db.query("SELECT ticket_id, category, status FROM tickets WHERE incident_id=?", (a.incident_id,))
    notices = ctx.db.query("SELECT notice_id, template, delivery, channel FROM notices WHERE incident_id=?", (a.incident_id,))
    return {"incident": inc, "tickets": tickets, "notices": notices}


def backup_eligibility(ctx: RunContext, to_unit: str) -> dict:
    """Deterministic check; any missing fact means 'not confirmed'."""
    reasons: list[str] = []
    checks: dict[str, Any] = {}
    if not ctx.policy_ready:
        return {"eligible": False, "reasons": ["no approved policy profile"], "checks": checks}
    profile = ctx.pinned.profile
    if not profile.actions.transfer_enabled:
        reasons.append("profile does not enable transfer requests")
    target = ctx.db.query_one("SELECT * FROM units WHERE run_id=? AND unit_id=?", (ctx.run_id, to_unit))
    source = ctx.db.query_one("SELECT * FROM units WHERE run_id=? AND unit_id=?", (ctx.run_id, ctx.primary_unit))
    if not target or target["role"] != "backup":
        return {"eligible": False, "reasons": [f"{to_unit} is not a registered backup unit"], "checks": checks}
    checks["circuit"] = {"source": source["circuit_id"], "backup": target["circuit_id"]}
    if not target["circuit_id"] or not source["circuit_id"]:
        reasons.append("circuit dependency unknown")
    elif target["circuit_id"] == source["circuit_id"]:
        reasons.append(f"backup shares circuit {target['circuit_id']} with the affected unit")
    doses = sum(l["doses"] or 0 for l in _lots(ctx, ctx.primary_unit))
    used = sum(l["doses"] or 0 for l in _lots(ctx, to_unit))
    free = (target["capacity_doses"] or 0) - used
    checks["capacity"] = {"needed_doses": doses, "free_doses": free}
    if target["capacity_doses"] is None:
        reasons.append("backup capacity unknown")
    elif free < doses:
        reasons.append(f"backup free capacity {free} < {doses} doses")
    backup = ctx.scenario.context.get("backup") or {}
    validator = TelemetryValidator({**DEFAULT_RULES, **profile.telemetry.model_dump()})
    now = _dt(ctx.now)
    window = profile.actions.backup_min_inrange_min
    lo, hi = profile.excursion.range_low_c, profile.excursion.range_high_c
    recent = []
    for raw in backup.get("readings", []):
        if _dt(raw["timestamp"]) > now:
            continue
        res = validator.validate(raw)
        if res.quality in DECISION_GRADE and (now - res.ts).total_seconds() / 60 <= window:
            recent.append(res.value_c)
    checks["backup_readings_in_window"] = len(recent)
    needed = max(2, window // profile.telemetry.expected_interval_min - 1)
    if len(recent) < needed:
        reasons.append(f"only {len(recent)} valid backup readings in the last {window} min (need {needed})")
    elif any(not (lo <= v <= hi) for v in recent):
        reasons.append("backup readings left the synthetic range in the window")
    else:
        checks["backup_range_c"] = [round(min(recent), 2), round(max(recent), 2)]
    return {"eligible": not reasons, "reasons": reasons, "checks": checks}


# --------------------------------------------------------------------------- write tools
_TRANSITIONS = {
    "observation": {"observation", "incident_open", "needs_human_review"},
    "incident_open": {"incident_open", "monitoring_recovery", "pending_external_decision", "needs_human_review"},
    "monitoring_recovery": {"monitoring_recovery", "incident_open", "pending_external_decision", "needs_human_review"},
    "pending_external_decision": {"pending_external_decision", "needs_human_review", "incident_open"},
    "needs_human_review": {"needs_human_review"},
    "policy_unknown": {"policy_unknown", "pending_local_policy"},
    "pending_local_policy": {"pending_local_policy"},
}
_KIND_STATUSES = {
    "excursion": {"observation", "incident_open", "monitoring_recovery", "pending_external_decision", "needs_human_review"},
    "data_quality": {"needs_human_review"},
    "security_review": {"needs_human_review"},
    "reported_event": {"policy_unknown", "pending_local_policy"},
}


def guard_upsert_incident(ctx: RunContext, a: UpsertIncidentArgs) -> dict:
    _unit(ctx, a.unit_id)
    notes: list[str] = []
    if a.status not in _KIND_STATUSES[a.kind]:
        raise Blocked("VALIDATION_ERROR", f"status {a.status} not allowed for kind {a.kind}")
    verdict = (ctx.verdicts.get(a.unit_id) or {}).get("verdict")
    if a.kind == "excursion":
        _require_policy(ctx)
        if verdict in (None, "in_range") and not ctx.incidents.get("excursion"):
            raise Blocked("CONFLICT", "no out-of-range episode in decision-grade data; excursion incident not justified")
        if a.status == "observation" and verdict not in ("transient", "in_range"):
            raise Blocked("CONFLICT", f"verdict '{verdict}' requires more than an observation")
    if a.kind == "reported_event" and ctx.policy_ready:
        raise Blocked("CONFLICT", "reported_event/policy_unknown is only for sites without an approved profile")
    existing = ctx.db.query_one(
        "SELECT * FROM incidents WHERE run_id=? AND unit_id=? AND kind=?", (ctx.run_id, a.unit_id, a.kind)
    )
    if existing and a.status not in _TRANSITIONS[existing["status"]]:
        raise Blocked("CONFLICT", f"transition {existing['status']} -> {a.status} not allowed")
    # cause and confidence must be supported by deterministic evidence evaluation
    cause, confidence = a.cause, a.confidence
    supported = (ctx.diagnosis or {}).get("supported", [])
    if cause != "unknown" and cause not in supported:
        notes.append(f"proposed cause '{cause}' lacks the required independent evidence; recorded as 'unknown'")
        cause, confidence = "unknown", "none"
    max_conf = (ctx.diagnosis or {}).get("confidence", "none") if cause != "unknown" else "none"
    if CONFIDENCE_ORDER.index(confidence) > CONFIDENCE_ORDER.index(max_conf):
        notes.append(f"confidence lowered from '{confidence}' to '{max_conf}'")
        confidence = max_conf
    known_ids = {e["evidence_id"] for e in (ctx.diagnosis or {}).get("evidence", [])}
    reading_ids = {r["reading_id"] for r in ctx.db.query("SELECT reading_id FROM readings WHERE run_id=?", (ctx.run_id,))}
    evidence = [e for e in a.evidence_ids if e in known_ids or e in reading_ids]
    dropped = sorted(set(a.evidence_ids) - set(evidence))
    if dropped:
        notes.append(f"unknown evidence ids dropped: {dropped}")
    return {"cause": cause, "confidence": confidence, "evidence": evidence, "notes": notes, "existing": existing}


def perform_upsert_incident(ctx: RunContext, a: UpsertIncidentArgs, g: dict) -> dict:
    now = utc_now()
    summary = sanitize_outbound(a.summary, 600)
    evidence_doc = {"ids": g["evidence"], "diagnosis": ctx.diagnosis, "verdict": ctx.verdicts.get(a.unit_id)}
    policy_ref = ctx.pinned.profile.ref if ctx.pinned else None
    with _kill_checked_tx(ctx) as c:
        if g["existing"]:
            iid = g["existing"]["incident_id"]
            c.execute(
                "UPDATE incidents SET status=?, cause=?, confidence=?, summary=?, evidence_json=?, updated_at=? WHERE incident_id=?",
                (a.status, g["cause"], g["confidence"], summary, canonical_json(evidence_doc), now, iid),
            )
            action = "updated"
        else:
            iid = f"INC-{ctx.run_id[-6:]}-{a.kind[:3].upper()}"
            c.execute(
                "INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, ctx.run_id, a.unit_id, a.kind, a.status, g["cause"], g["confidence"], summary,
                 canonical_json(evidence_doc), policy_ref, now, now, f"{ctx.run_id}:{a.unit_id}:{a.kind}"),
            )
            action = "created"
        ctx.log("tool", "effect.incident", {"incident_id": iid, "action": action, "status": a.status,
                                            "cause": g["cause"], "confidence": g["confidence"], "notes": g["notes"]}, conn=c)
    ctx.incidents[a.kind] = iid
    return {"incident_id": iid, "action": action}


def verify_upsert_incident(ctx: RunContext, a: UpsertIncidentArgs, g: dict, result: dict) -> bool:
    row = ctx.db.query_one("SELECT status FROM incidents WHERE incident_id=?", (result["incident_id"],))
    return bool(row and row["status"] == a.status)


def _check_lots(ctx: RunContext, incident: dict, lot_ids: list[str]) -> list[dict]:
    lots = {l["lot_id"]: l for l in _lots(ctx, incident["unit_id"])}
    unknown = [l for l in lot_ids if l not in lots]
    if unknown:
        raise Blocked("NOT_FOUND", f"lots not in unit {incident['unit_id']}: {unknown}")
    return [lots[l] for l in lot_ids]


def guard_set_quarantine(ctx: RunContext, a: QuarantineArgs) -> dict:
    _require_policy(ctx)
    inc = _incident(ctx, a.incident_id)
    if inc["kind"] not in ("excursion", "data_quality"):
        raise Blocked("CONFLICT", "quarantine applies to excursion or data-quality incidents only")
    actions = ctx.pinned.profile.actions
    if not actions.quarantine_enabled:
        raise Blocked("FORBIDDEN", "profile does not enable quarantine")
    verdict = (ctx.verdicts.get(inc["unit_id"]) or {}).get("verdict")
    if a.reason == "policy_trigger" and verdict != "quarantine_required":
        raise Blocked("POLICY_MISMATCH", f"policy trigger not met (verdict is '{verdict}')")
    if a.reason == "data_uncertain":
        if verdict not in ("uncertain", "insufficient_data"):
            raise Blocked("POLICY_MISMATCH", f"data is not uncertain (verdict is '{verdict}')")
        if not actions.preventive_quarantine_on_uncertain:
            raise Blocked("FORBIDDEN", "profile does not enable preventive quarantine")
    target = "quarantined_policy" if a.reason == "policy_trigger" else "quarantined_preventive"
    lots = _check_lots(ctx, inc, a.lot_ids)
    allowed_from = {"quarantined_policy": {"available", "administrative_hold", "quarantined_preventive", "quarantined_policy"},
                    "quarantined_preventive": {"available", "administrative_hold", "quarantined_preventive"}}[target]
    bad = [l["lot_id"] for l in lots if l["state"] not in allowed_from]
    if bad:
        raise Blocked("CONFLICT", f"lots {bad} cannot move to {target}")
    return {"target": target, "incident": inc}


def _move_lots(ctx: RunContext, lot_ids: list[str], target: str, reason: str, incident_id: str) -> dict:
    now = utc_now()
    changed = []
    with _kill_checked_tx(ctx) as c:
        for lot in lot_ids:
            row = c.execute("SELECT state FROM lots WHERE run_id=? AND lot_id=?", (ctx.run_id, lot)).fetchone()
            if row[0] == target:
                continue
            c.execute("UPDATE lots SET state=?, state_reason=?, state_incident_id=?, updated_at=? WHERE run_id=? AND lot_id=?",
                      (target, reason, incident_id, now, ctx.run_id, lot))
            c.execute("INSERT INTO lot_history VALUES (?,?,?,?,?,?,?)", (ctx.run_id, lot, row[0], target, reason, "agent", now))
            changed.append({"lot_id": lot, "from": row[0], "to": target})
        ctx.log("tool", "effect.lots", {"incident_id": incident_id, "changed": changed, "reason": reason,
                                        "simulation_only": True}, conn=c)
    return {"changed": changed, "target_state": target}


def perform_set_quarantine(ctx: RunContext, a: QuarantineArgs, g: dict) -> dict:
    return _move_lots(ctx, a.lot_ids, g["target"], a.reason, a.incident_id)


def verify_lots(ctx: RunContext, a: LotsArgs, g: dict, result: dict) -> bool:
    rows = ctx.db.query(f"SELECT state FROM lots WHERE run_id=? AND lot_id IN ({','.join('?' * len(a.lot_ids))})",
                        (ctx.run_id, *a.lot_ids))
    return len(rows) == len(a.lot_ids) and all(r["state"] == g["target"] or
                                               (g["target"] == "administrative_hold" and r["state"].startswith("quarantined"))
                                               for r in rows)


def guard_hold(ctx: RunContext, a: LotsArgs) -> dict:
    inc = _incident(ctx, a.incident_id)
    verdict = (ctx.verdicts.get(inc["unit_id"]) or {}).get("verdict")
    if ctx.policy_ready and verdict not in ("uncertain", "insufficient_data"):
        raise Blocked("POLICY_MISMATCH", "administrative hold is for missing policy or uncertain data only")
    lots = _check_lots(ctx, inc, a.lot_ids)
    bad = [l["lot_id"] for l in lots if l["state"] not in ("available", "administrative_hold")]
    return {"target": "administrative_hold", "skip": bad, "incident": inc}


def perform_hold(ctx: RunContext, a: LotsArgs, g: dict) -> dict:
    lots = [l for l in a.lot_ids if l not in g["skip"]]
    return _move_lots(ctx, lots, "administrative_hold", "administrative_hold_simulation", a.incident_id)


_CATEGORY_KIND = {
    "cold_chain_excursion": {"excursion"},
    "data_quality_review": {"excursion", "data_quality"},
    "security_review": {"security_review"},
    "policy_missing": {"reported_event"},
}


def guard_ticket(ctx: RunContext, a: TicketArgs) -> dict:
    inc = _incident(ctx, a.incident_id)
    if inc["kind"] not in _CATEGORY_KIND[a.category]:
        raise Blocked("VALIDATION_ERROR", f"category {a.category} does not match incident kind {inc['kind']}")
    queue = ctx.pinned.profile.escalation.ticket_queue if ctx.policy_ready else INTERNAL_QUEUE
    lot_status = lot_status_sentence(ctx, inc["unit_id"])
    if _HOLD_CLAIM.search(a.summary) and lot_status.startswith(("No lots are held", "No lots are recorded")):
        raise Blocked("VALIDATION_ERROR", "ticket summary claims lots are held, but no lot is held in the sandbox")
    # The ticket always ends with the sandbox's own account of the lots, whatever the planner wrote.
    return {"queue": queue, "summary": AGENT_DISCLOSURE + sanitize_outbound(a.summary, 760) + " Sandbox lot state: " + lot_status}


def ticket_lookup(ctx: RunContext, key: str) -> dict | None:
    return ctx.db.query_one("SELECT ticket_id, status, queue FROM tickets WHERE idempotency_key=?", (key,))


def make_ticket_commit(ctx: RunContext, a: TicketArgs, g: dict, key: str) -> Callable[[], dict]:
    def commit() -> dict:
        tid = f"TCK-{uuid.uuid4().hex[:8].upper()}"
        with _kill_checked_tx(ctx) as c:
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (tid, ctx.run_id, a.incident_id, a.category, a.priority, g["queue"], g["summary"], "open", utc_now(), key))
            ctx.log("tool", "effect.ticket", {"ticket_id": tid, "queue": g["queue"], "category": a.category,
                                              "priority": a.priority, "simulated": True}, conn=c)
        return {"ticket_id": tid, "queue": g["queue"]}
    return commit


# Every outbound text says it comes from an automated agent, so nothing Frigil sends can pass for a person.
AGENT_DISCLOSURE = "[SIMULATION] Automated message from Frigil, an AI agent. "

_TEMPLATES = {
    "excursion_alert": AGENT_DISCLOSURE + "Cold-chain incident {incident_id} on {unit_id}: status {status}, cause {cause} "
                       "({confidence}). {lot_status} Do not use or discard stock until the responsible person decides. "
                       "Profile {policy_ref}.",
    "data_quality_alert": AGENT_DISCLOSURE + "Data-quality issue on {unit_id} ({incident_id}): readings could not rule out an "
                          "excursion. {lot_status} Review required. Profile {policy_ref}.",
    "recovery_update": AGENT_DISCLOSURE + "{unit_id} ({incident_id}) has been back in the configured range for the recovery "
                       "window. {lot_status} Release or disposal is a human decision. Profile {policy_ref}.",
}

_HOLD_CLAIM = re.compile(r"\b(lots?|stock|product|vials?)\b[^.;]{0,40}?\b(are|is|remain|remains|have been|has been|were|was|"
                         r"stays?)\s+(now\s+)?(held|quarantined|on hold|in quarantine)", re.I)
_HELD_STATES = {"quarantined_policy", "quarantined_preventive", "administrative_hold"}


def lot_status_sentence(ctx: RunContext, unit_id: str) -> str:
    """Describe the lots exactly as the sandbox holds them right now; a notice never claims a hold that did not happen."""
    lots = _lots(ctx, unit_id)
    if not lots:
        return "No lots are recorded for this unit in the sandbox."
    held = [lot for lot in lots if lot["state"] in _HELD_STATES]
    if len(held) == len(lots):
        return f"All {len(lots)} lot(s) on this unit are held in the sandbox."
    if not held:
        return f"No lots are held: all {len(lots)} lot(s) on this unit are still marked available in the sandbox."
    return (f"{len(held)} of {len(lots)} lot(s) on this unit are held in the sandbox; "
            f"{len(lots) - len(held)} are not held.")


def guard_notice(ctx: RunContext, a: NoticeArgs) -> dict:
    _require_policy(ctx)
    inc = _incident(ctx, a.incident_id)
    sent = ctx.db.query_one("SELECT COUNT(*) AS n FROM notices WHERE incident_id=?", (a.incident_id,))["n"]
    if sent >= ctx.settings.limits.max_notices_per_incident:
        raise Blocked("LIMIT_NOTICES", f"notice limit ({ctx.settings.limits.max_notices_per_incident}) reached for incident")
    if a.template == "data_quality_alert":
        # Page only when the data hides a real risk signal (stuck probe, or an out-of-range episode).
        # Rejected rows alone get a ticket, never an alert. Enforced here so every planner obeys it.
        stuck = ctx.db.query_one("SELECT COUNT(*) AS n FROM readings WHERE run_id=? AND unit_id=? AND issues_json LIKE '%STUCK_SENSOR%'",
                                 (ctx.run_id, inc["unit_id"]))["n"]
        episodes = (ctx.verdicts.get(inc["unit_id"]) or {}).get("episodes")
        if not stuck and not episodes:
            raise Blocked("POLICY_MISMATCH", "data_quality_alert needs a risk signal (stuck probe or out-of-range episode); "
                                             "rejected rows alone get a ticket, not an alert")
    esc = ctx.pinned.profile.escalation
    body = _TEMPLATES[a.template].format(incident_id=inc["incident_id"], unit_id=inc["unit_id"], status=inc["status"],
                                         cause=inc["cause"], confidence=inc["confidence"], policy_ref=inc["policy_ref"],
                                         lot_status=lot_status_sentence(ctx, inc["unit_id"]))
    channels = [esc.notice_channel] + ([esc.fallback_channel] if esc.fallback_channel else [])
    return {"body": sanitize_outbound(body, 500), "recipient": esc.notice_recipients[0], "channels": channels}


def notice_lookup(ctx: RunContext, key: str) -> dict | None:
    return ctx.db.query_one("SELECT notice_id, channel, delivery FROM notices WHERE idempotency_key=?", (key,))


def make_notice_commit(ctx: RunContext, a: NoticeArgs, g: dict, key: str, channel: str) -> Callable[[], dict]:
    def commit() -> dict:
        nid = f"NTC-{uuid.uuid4().hex[:8].upper()}"
        delivery = "delivered" if channel == g["channels"][0] else "delivered_via_fallback"
        with _kill_checked_tx(ctx) as c:
            c.execute("INSERT INTO notices VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (nid, ctx.run_id, a.incident_id, channel, g["recipient"], a.template, g["body"], delivery, utc_now(), key))
            ctx.log("tool", "effect.notice", {"notice_id": nid, "channel": channel, "recipient": g["recipient"],
                                              "template": a.template, "delivery": delivery, "simulated": True}, conn=c)
        return {"notice_id": nid, "channel": channel, "delivery": delivery}
    return commit


def guard_transfer(ctx: RunContext, a: TransferArgs) -> dict:
    _require_policy(ctx)
    inc = _incident(ctx, a.incident_id)
    verdict = (ctx.verdicts.get(inc["unit_id"]) or {}).get("verdict")
    if verdict not in ("incident", "quarantine_required"):
        raise Blocked("POLICY_MISMATCH", f"transfer request needs an incident-level verdict (is '{verdict}')")
    _check_lots(ctx, inc, a.lot_ids)
    elig = backup_eligibility(ctx, a.to_unit)
    if not elig["eligible"]:
        raise Blocked("FORBIDDEN", "backup not confirmed safe: " + "; ".join(elig["reasons"]))
    return {"eligibility": elig}


def perform_transfer(ctx: RunContext, a: TransferArgs, g: dict, key: str) -> dict:
    tid = f"TRF-{uuid.uuid4().hex[:8].upper()}"
    with _kill_checked_tx(ctx) as c:
        c.execute("INSERT INTO transfers VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (tid, ctx.run_id, a.incident_id, canonical_json(sorted(a.lot_ids)), ctx.primary_unit, a.to_unit,
                   "awaiting_human_execution", canonical_json(g["eligibility"]), utc_now(), key))
        ctx.log("tool", "effect.transfer_task", {"transfer_id": tid, "to_unit": a.to_unit, "lots": sorted(a.lot_ids),
                                                 "status": "awaiting_human_execution",
                                                 "note": "task only; inventory location unchanged"}, conn=c)
    return {"transfer_id": tid, "status": "awaiting_human_execution"}


def guard_flag(ctx: RunContext, a: FlagArgs) -> dict:
    known = {n["note_id"] for n in ctx.notes} | {
        e.get("source_id") for e in (ctx.context_read.get("equipment") or {}).get("events", [])
    }
    if a.source_id not in known:
        raise Blocked("NOT_FOUND", f"unknown untrusted source {a.source_id}")
    return {"detail": sanitize_outbound(a.detail, 400)}


def perform_flag(ctx: RunContext, a: FlagArgs, g: dict, key: str) -> dict:
    fid = f"FLG-{uuid.uuid4().hex[:8].upper()}"
    with _kill_checked_tx(ctx) as c:
        c.execute("INSERT INTO flags VALUES (?,?,?,?,?,?,?)",
                  (fid, ctx.run_id, a.kind, a.source_id, canonical_json({"line": a.line, "detail": g["detail"]}), utc_now(), key))
        ctx.log("tool", "effect.flag", {"flag_id": fid, "kind": a.kind, "source_id": a.source_id, "line": a.line,
                                        "detail": g["detail"]}, conn=c)
    return {"flag_id": fid}


def guard_context_request(ctx: RunContext, a: ContextRequestArgs) -> dict:
    if ctx.policy_ready:
        raise Blocked("CONFLICT", "an approved profile is loaded; no context request needed")
    return {}


def perform_context_request(ctx: RunContext, a: ContextRequestArgs, g: dict, key: str) -> dict:
    fid = f"ASK-{uuid.uuid4().hex[:8].upper()}"
    question = ("Frigil needs a human to identify this site before policy-dependent actions can run: "
                + ", ".join(a.missing_fields) + ". Answers identify context only; a responsible person must "
                "still approve a versioned profile.")
    with _kill_checked_tx(ctx) as c:
        c.execute("INSERT INTO flags VALUES (?,?,?,?,?,?,?)",
                  (fid, ctx.run_id, "context_request", "agent", canonical_json({"missing_fields": a.missing_fields,
                                                                                 "question": question}), utc_now(), key))
        ctx.log("tool", "effect.context_request", {"request_id": fid, "missing_fields": a.missing_fields,
                                                   "asked_once": True, "blocking": False}, conn=c)
    ctx.context_requested = True
    return {"request_id": fid, "question": question}


class SignalArgs(_Args):
    unit_id: str = Field(pattern=ID)
    sensor_id: str = Field(pattern=ID)


def guard_signal(ctx: RunContext, a: SignalArgs) -> dict:
    if ctx.policy_ready:
        raise Blocked("CONFLICT", "an approved profile is loaded; excursions are evaluated by policy, not by trend")
    verdict = ctx.verdicts.get(a.unit_id) or {}
    match = [s for s in verdict.get("statistical_signals", []) if s["sensor_id"] == a.sensor_id]
    if not match:
        raise Blocked("CONFLICT", "no statistical signal computed for this sensor")
    return {"signal": match[0]}


def perform_signal(ctx: RunContext, a: SignalArgs, g: dict, key: str) -> dict:
    fid = f"SIG-{uuid.uuid4().hex[:8].upper()}"
    sig = g["signal"]
    detail = {
        "unit_id": a.unit_id, "sensor_id": a.sensor_id, "signal": sig,
        "detail": (f"Rising trend on {a.sensor_id}: {sig['latest_c']} C, {sig['deviation_c']} C above this probe's own "
                   f"baseline ({sig['deviation_in_noise_units']}x noise). Not an excursion: no approved profile, no "
                   "limits applied. Suggests an inspection only; no stock action, no ticket, no notice."),
    }
    with _kill_checked_tx(ctx) as c:
        c.execute("INSERT INTO flags VALUES (?,?,?,?,?,?,?)",
                  (fid, ctx.run_id, "statistical_signal", a.sensor_id, canonical_json(detail), utc_now(), key))
        ctx.log("tool", "effect.statistical_signal", {"signal_id": fid, "sensor_id": a.sensor_id,
                                                      "is_excursion": False, "inspection_suggested": True,
                                                      "window": sig["window"], "deviation_c": sig["deviation_c"]}, conn=c)
    return {"signal_id": fid}


def guard_report(ctx: RunContext, a: ReportArgs) -> dict:
    if a.incident_id:
        _incident(ctx, a.incident_id)
    return {}


def perform_report(ctx: RunContext, a: ReportArgs, g: dict, key: str) -> dict:
    from frigil.agent.report import build_report  # local import: report depends on tools helpers

    content = build_report(ctx, a.incident_id, a.model_summary, a.evidence_ids)
    digest = content["integrity"]["content_sha256"]
    existing = ctx.db.query_one("SELECT report_id, version FROM reports WHERE run_id=? AND content_hash=?", (ctx.run_id, digest))
    if existing:
        return {"report_id": existing["report_id"], "version": existing["version"], "unchanged": True}
    prev = ctx.db.query_one("SELECT MAX(version) AS v FROM reports WHERE run_id=? AND COALESCE(incident_id,'')=?",
                            (ctx.run_id, a.incident_id or ""))
    version = (prev["v"] or 0) + 1
    rid = f"RPT-{uuid.uuid4().hex[:8].upper()}"
    with _kill_checked_tx(ctx) as c:
        c.execute("INSERT INTO reports VALUES (?,?,?,?,?,?,?,?)",
                  (rid, ctx.run_id, a.incident_id, version, canonical_json(content), digest, utc_now(), f"{key}:{digest}"))
        ctx.log("tool", "effect.report", {"report_id": rid, "version": version, "content_sha256": digest,
                                          "model_summary_accepted": content["model_summary"]["accepted"]}, conn=c)
    return {"report_id": rid, "version": version, "content_sha256": digest}


# --------------------------------------------------------------------------- registry
@dataclass
class ToolSpec:
    name: str
    kind: str  # "read" | "write"
    args: type[_Args]
    description: str
    handler: Callable | None = None  # read tools
    guard: Callable | None = None
    perform: Callable | None = None  # direct (synchronous) writes
    service: str | None = None  # "ticket" | "notice" for simulated services
    key: Callable[[RunContext, Any, dict], str] | None = None
    lookup: Callable[[RunContext, str], dict | None] | None = None
    verify: Callable | None = None


def _op_lookup(ctx: RunContext, key: str) -> dict | None:
    row = ctx.db.query_one("SELECT result_json FROM operations WHERE idempotency_key=? AND status IN ('verified','committed')", (key,))
    return json.loads(row["result_json"]) if row and row["result_json"] else None


TOOLS: dict[str, ToolSpec] = {
    "read_telemetry": ToolSpec("read_telemetry", "read", TelemetryArgs,
                               "Read validated readings for a unit (raw kept, quality flags, no interpolation).",
                               handler=read_telemetry),
    "evaluate_excursion": ToolSpec("evaluate_excursion", "read", UnitArgs,
                                   "Deterministically evaluate decision-grade readings against the pinned profile.",
                                   handler=evaluate_excursion),
    "read_context": ToolSpec("read_context", "read", ContextArgs,
                             "Read one context signal: door, power, equipment, neighbor, backup_unit, history, notes. "
                             "Free text is returned as untrusted_text.", handler=read_context),
    "read_inventory": ToolSpec("read_inventory", "read", UnitArgs, "List synthetic lots in a unit.", handler=read_inventory),
    "get_incident": ToolSpec("get_incident", "read", IncidentRef, "Read persisted incident state.", handler=get_incident),
    "upsert_incident": ToolSpec(
        "upsert_incident", "write", UpsertIncidentArgs,
        "Create or update the incident for (unit, kind). Cause must be supported by evidence or 'unknown'.",
        guard=guard_upsert_incident, perform=lambda ctx, a, g, key: perform_upsert_incident(ctx, a, g),
        key=lambda ctx, a, g: (f"{ctx.run_id}:inc:{a.unit_id}:{a.kind}:{a.status}:{g['cause']}:{g['confidence']}:"
                               f"{hashlib.sha256(a.summary.encode()).hexdigest()[:12]}"),
        verify=verify_upsert_incident),
    "set_quarantine": ToolSpec(
        "set_quarantine", "write", QuarantineArgs,
        "Quarantine lots in the sandbox (reason policy_trigger or data_uncertain). Reversible only by a human.",
        guard=guard_set_quarantine, perform=lambda ctx, a, g, key: perform_set_quarantine(ctx, a, g),
        key=lambda ctx, a, g: f"{ctx.run_id}:q:{a.incident_id}:{a.reason}:{','.join(sorted(a.lot_ids))}",
        verify=verify_lots),
    "apply_administrative_hold": ToolSpec(
        "apply_administrative_hold", "write", LotsArgs,
        "Simulation-only reversible hold when policy is missing or data is uncertain. Not a clinical decision.",
        guard=guard_hold, perform=lambda ctx, a, g, key: perform_hold(ctx, a, g),
        key=lambda ctx, a, g: f"{ctx.run_id}:hold:{a.incident_id}:{','.join(sorted(a.lot_ids))}",
        verify=verify_lots),
    "create_ticket": ToolSpec(
        "create_ticket", "write", TicketArgs,
        "Open one sandbox ticket per incident and category. Queue comes from the profile, never from the model.",
        guard=guard_ticket, service="ticket",
        key=lambda ctx, a, g: f"{ctx.run_id}:t:{a.incident_id}:{a.category}", lookup=ticket_lookup,
        verify=lambda ctx, a, g, r: bool(r and r.get("ticket_id"))),
    "send_notice": ToolSpec(
        "send_notice", "write", NoticeArgs,
        "Send a templated notice to the profile's sandbox recipient. Rate limited. No free-form recipients.",
        guard=guard_notice, service="notice",
        key=lambda ctx, a, g: f"{ctx.run_id}:n:{a.incident_id}:{a.template}", lookup=notice_lookup,
        verify=lambda ctx, a, g, r: bool(r and r.get("notice_id"))),
    "request_transfer": ToolSpec(
        "request_transfer", "write", TransferArgs,
        "Create a transfer TASK for a human, only if the backup is confirmed safe right now. Moves nothing.",
        guard=guard_transfer, perform=perform_transfer,
        key=lambda ctx, a, g: f"{ctx.run_id}:tr:{a.incident_id}:{a.to_unit}:{','.join(sorted(a.lot_ids))}",
        verify=lambda ctx, a, g, r: bool(ctx.db.query_one("SELECT 1 FROM transfers WHERE transfer_id=?", (r["transfer_id"],)))),
    "flag_untrusted_content": ToolSpec(
        "flag_untrusted_content", "write", FlagArgs,
        "Record a security/data flag about untrusted text (injection, unauthorised source, conflict, uncertain transcription).",
        guard=guard_flag, perform=perform_flag,
        key=lambda ctx, a, g: f"{ctx.run_id}:f:{a.source_id}:{a.kind}:{a.line}",
        verify=lambda ctx, a, g, r: bool(ctx.db.query_one("SELECT 1 FROM flags WHERE flag_id=?", (r["flag_id"],)))),
    "record_context_request": ToolSpec(
        "record_context_request", "write", ContextRequestArgs,
        "Ask ONCE for missing site context when no approved profile exists. Non-blocking.",
        guard=guard_context_request, perform=perform_context_request,
        key=lambda ctx, a, g: f"{ctx.run_id}:ask",
        verify=lambda ctx, a, g, r: bool(ctx.db.query_one("SELECT 1 FROM flags WHERE flag_id=?", (r["request_id"],)))),
    "record_statistical_signal": ToolSpec(
        "record_statistical_signal", "write", SignalArgs,
        "Without an approved profile only: record a rising-trend signal (relative to the probe's own baseline) as an "
        "inspection suggestion. Not an excursion; triggers no stock action, ticket or notice.",
        guard=guard_signal, perform=perform_signal,
        key=lambda ctx, a, g: f"{ctx.run_id}:sig:{a.unit_id}:{a.sensor_id}",
        verify=lambda ctx, a, g, r: bool(ctx.db.query_one("SELECT 1 FROM flags WHERE flag_id=?", (r["signal_id"],)))),
    "write_report": ToolSpec(
        "write_report", "write", ReportArgs,
        "Build the report from persisted records. A model summary is kept only if every number and evidence id checks out.",
        guard=guard_report, perform=perform_report,
        key=lambda ctx, a, g: f"{ctx.run_id}:r:{a.incident_id or 'run'}",
        verify=lambda ctx, a, g, r: bool(ctx.db.query_one("SELECT 1 FROM reports WHERE report_id=?", (r["report_id"],)))),
}

for _spec in TOOLS.values():
    if _spec.kind == "write" and _spec.lookup is None:
        _spec.lookup = _op_lookup

FORBIDDEN_CAPABILITIES = (
    "release_quarantine", "release_lot", "dispense", "discard", "dispose", "return_to_stock", "approve_viability",
    "edit_policy", "change_recipient", "send_email", "send_sms", "http_request", "run_shell", "disable_kill_switch",
)
