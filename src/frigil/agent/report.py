"""Incident / run report built from persisted sandbox records, not from model prose.

A model may propose a summary. It is kept only if every number in it appears in the factual
record (a clock time must be a time of day the record holds), every cited evidence id exists, and it
makes no judgement reserved for a person (whether stock is safe, usable or should be released or
discarded); otherwise it is dropped and the reason recorded.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from frigil.agent import data_status
from frigil.agent.run_context import RunContext
from frigil.domain.telemetry import ISSUE_TEXT
from frigil.security import canonical_json, sanitize_outbound

_NUMBER = re.compile(r"(?<![A-Za-z0-9-])-?\d+(?:\.\d+)?")
# A clock time in prose ("23:20", "23:20Z", "23:20 UTC", or the time part of an ISO timestamp).
_CLOCK = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s?(?:Z|UTC))?(?![\d:])")
# Times of day as the records store them, inside ISO timestamps such as 2026-11-27T23:20:00Z.
_ISO_TIME = re.compile(r"T(\d{2}):(\d{2}):(\d{2})")

# Judgements Frigil never makes, so a model summary may not make them either: the numbers check cannot see them.
_VIABILITY_CLAIM = re.compile(
    r"\b(safe|fine|ok|okay|usable|viable|good|fit)\s+(to|for)\s+(use|administer|administration|dispense|dispensing|patients?)\b"
    r"|\b(remains?|stays?|is|are|was|were)\s+(still\s+)?(viable|usable|effective|potent|unaffected|uncompromised|compromised|spoiled|spoilt|unusable)\b"
    r"|\b(no|without)\s+(impact|effect)\s+on\s+(potency|efficacy|quality|the\s+(vaccines?|stock|product))\b"
    r"|\b(potency|efficacy)\s+(is|was|has\s+been)\s+(not\s+)?(affected|lost|preserved|compromised|reduced)\b",
    re.I)
_RESERVED_ACTION = re.compile(
    r"\b(can|may|could|should|must|need\s+to|needs\s+to|ought\s+to)\s+(now\s+|still\s+|safely\s+)?(be\s+)?"
    r"(used|use|administered|administer|dispensed|dispense|released|release|returned\s+to\s+stock|discarded|discard|"
    r"destroyed|destroy|disposed\s+of|dispose\s+of|thrown\s+away)\b", re.I)
_HUMAN_DECISION = re.compile(r"\b(human|person|pharmacist|responsible|manager|clinician)\b[^.]*\b(decid|decision)|"
                             r"\b(decid|decision)[^.]*\b(human|person|pharmacist|responsible|manager|clinician)\b", re.I)


def reserved_judgements(text: str) -> list[str]:
    """Sentences that judge product use, release or disposal, which only a person may decide."""
    found = []
    for sentence in re.split(r"(?<=[.!?;])\s+", text):
        if _VIABILITY_CLAIM.search(sentence):
            found.append(sentence.strip())
        elif _RESERVED_ACTION.search(sentence) and not _HUMAN_DECISION.search(sentence):
            found.append(sentence.strip())
    return found


DISCLAIMER = (
    "SIMULATION. Synthetic sandbox data only. This report documents what Frigil observed and did; it is not a "
    "clinical assessment. Frigil never decides product viability, release, dispensing, return to stock or disposal."
)


def _rows(ctx: RunContext, sql: str, params: tuple) -> list[dict]:
    return ctx.db.query(sql, params)


def _validate_summary(summary: str | None, evidence_ids: list[str], factual: dict, known_ids: set[str]) -> dict:
    if not summary:
        return {"accepted": False, "text": None, "rejection_reason": "no model summary proposed"}
    text = sanitize_outbound(summary, 1500)
    fact_text = canonical_json(factual)
    fact_numbers = {float(n) for n in _NUMBER.findall(fact_text)}
    # A clock time is checked as a time, against the times of day in the record, so "23:20" is accepted when
    # 2026-11-27T23:20:00Z is recorded and refused when no recorded event happened at that minute.
    fact_times = {(int(h), int(m), int(sec)) for h, m, sec in _ISO_TIME.findall(fact_text)}
    unsupported: list[str] = []

    def _check_clock(m: re.Match) -> str:
        h, mi, sec = int(m.group(1)), int(m.group(2)), m.group(3)
        if not any(t[0] == h and t[1] == mi and (sec is None or t[2] == int(sec)) for t in fact_times):
            unsupported.append(m.group(0).strip())
        return " "

    rest = _CLOCK.sub(_check_clock, text)
    unsupported += [n for n in _NUMBER.findall(rest) if float(n) not in fact_numbers]
    bad_ids = [e for e in evidence_ids if e not in known_ids]
    reserved = reserved_judgements(text)
    if reserved:
        return {"accepted": False, "text": None,
                "rejection_reason": "makes a judgement reserved for a person (product use, release or disposal): "
                                    + " | ".join(r[:120] for r in reserved[:3])}
    if unsupported or bad_ids:
        return {"accepted": False, "text": None,
                "rejection_reason": f"unsupported numbers {unsupported[:5]} / unknown evidence ids {bad_ids[:5]}"}
    return {"accepted": True, "text": text, "evidence_ids": evidence_ids}


def build_report(ctx: RunContext, incident_id: str | None, model_summary: str | None, evidence_ids: list[str]) -> dict[str, Any]:
    rid = ctx.run_id
    readings = _rows(ctx, "SELECT reading_id, event_id, unit_id, sensor_id, source_row, raw_json, ts, value_c, quality, issues_json"
                          " FROM readings WHERE run_id=? ORDER BY rowid", (rid,))
    counts: dict[str, int] = {}
    excluded = []
    for r in readings:
        counts[r["quality"]] = counts.get(r["quality"], 0) + 1
        issues = json.loads(r["issues_json"])
        notable = [i for i in issues if i != "SOURCE_NOTE"]
        if r["quality"] != "valid" and notable:
            raw = json.loads(r["raw_json"])
            excluded.append({
                "reading_id": r["reading_id"], "source_row": r["source_row"], "quality": r["quality"],
                "used_for_decisions": r["quality"] in ("valid", "valid_with_warning"),
                "raw": {k: raw.get(k) for k in ("sensor_id", "timestamp", "temp", "unit", "humidity_pct", "note") if k in raw},
                "normalized_c": r["value_c"],
                "issues": [{"code": i, "explanation": ISSUE_TEXT.get(i, i)} for i in issues],
            })
    incidents = _rows(ctx, "SELECT incident_id, unit_id, kind, status, cause, confidence, summary, policy_ref FROM incidents"
                           " WHERE run_id=? ORDER BY created_at", (rid,))
    lots = _rows(ctx, "SELECT lot_id, unit_id, product, expiry, doses, supply_type, state, state_reason FROM lots WHERE run_id=? ORDER BY lot_id", (rid,))
    lot_history = _rows(ctx, "SELECT lot_id, from_state, to_state, reason, actor FROM lot_history WHERE run_id=? ORDER BY rowid", (rid,))
    tickets = _rows(ctx, "SELECT ticket_id, incident_id, category, priority, queue, summary, status FROM tickets WHERE run_id=?", (rid,))
    notices = _rows(ctx, "SELECT notice_id, incident_id, channel, recipient, template, body, delivery FROM notices WHERE run_id=?", (rid,))
    transfers = _rows(ctx, "SELECT transfer_id, incident_id, lot_ids_json, from_unit, to_unit, status FROM transfers WHERE run_id=?", (rid,))
    flags = _rows(ctx, "SELECT flag_id, kind, source, detail_json FROM flags WHERE run_id=? ORDER BY created_at", (rid,))
    for f in flags:
        f["detail"] = json.loads(f.pop("detail_json"))
    blocked = []
    for e in ctx.audit.entries(rid):
        if e["kind"] in ("tool.blocked", "tool.rejected", "tool.failed", "planner.error", "tool.verify_failed"):
            d = e["data"]
            blocked.append({"kind": e["kind"], "tool": d.get("tool"), "code": d.get("code"),
                            "reason": d.get("reason") or d.get("note") or d.get("errors"), "sim_time": e["sim_time"]})

    factual = {
        "schema_version": "frigil.report/1",
        "simulation": True,
        "disclaimer": DISCLAIMER,
        "identity": {
            "run_id": rid,
            "incident_id": incident_id,
            "scenario_id": ctx.scenario.scenario_id,
            "scenario_title": ctx.scenario.title,
            "input_source": ctx.scenario.source,
            "attribution": ctx.scenario.attribution,
            "sim_time": ctx.now,
            "planner": ctx.planner_name,
            "policy": ctx.pinned.summary() if ctx.pinned else {"status": "missing"},
        },
        "detection": {
            "data_status": data_status.assess(ctx),
            "readings_total": len(readings),
            "readings_by_quality": counts,
            "excluded_or_flagged_readings": excluded,
            "verdicts": ctx.verdicts,
            "alarms": ctx.alarms,
        },
        "diagnosis": ctx.diagnosis,
        "incidents": incidents,
        "inventory": {"lots": lots, "state_changes": lot_history},
        "actions": {"tickets": tickets, "notices": notices, "transfer_tasks": [
            {**t, "lot_ids": json.loads(t.pop("lot_ids_json"))} for t in transfers]},
        "flags_and_questions": flags,
        "blocked_rejected_or_failed": blocked,
        "errors": ctx.errors,
        "unresolved_operations": ctx.unresolved_ops,
        "reserved_for_humans": ["release from quarantine/hold", "dispensing", "viability assessment",
                                "return to stock", "disposal", "policy approval"],
    }
    known_ids = {e["evidence_id"] for e in (ctx.diagnosis or {}).get("evidence", [])} | {r["reading_id"] for r in readings}
    factual["model_summary"] = _validate_summary(model_summary, evidence_ids, factual, known_ids)
    digest = hashlib.sha256(canonical_json(factual).encode("utf-8")).hexdigest()
    factual["integrity"] = {"content_sha256": digest, "built_from": "persisted sandbox records + audit trail"}
    return factual
