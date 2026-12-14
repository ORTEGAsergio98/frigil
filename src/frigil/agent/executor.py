"""Deterministic tool executor: the authority boundary between proposals and effects.

For every proposed call it checks, in order: kill switch and hard limits, tool exists,
strict argument schema, tool-specific guard (policy, state, permissions), idempotency.
Writes record a durable intent, perform the effect inside a transaction that re-checks
the kill switch, then read the state back to verify. Timeouts are reconciled by key
before any retry, so effects are never duplicated.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from pydantic import ValidationError

from frigil.agent.run_context import RunContext, RunStopped
from frigil.agent.tools import (
    FORBIDDEN_CAPABILITIES,
    TOOLS,
    Blocked,
    ToolResult,
    ToolSpec,
    make_notice_commit,
    make_ticket_commit,
)
from frigil.sandbox.audit import utc_now
from frigil.sandbox.services import ServiceRegistry, ServiceTimeout, ServiceUnavailable
from frigil.security import canonical_json


def _summarise(data: dict[str, Any], limit: int = 1800) -> dict[str, Any]:
    text = canonical_json(data)
    if len(text) <= limit:
        return data
    return {"truncated": True, "preview": text[:limit]}


def _remember_block(ctx: RunContext, tool: str, args: Any, b: Blocked) -> None:
    """Keep refused proposals visible to the planner, so a model does not re-propose them every round."""
    entry = {"tool": tool, "code": b.code, "reason": b.reason, "sim_time": ctx.now}
    if tool == "read_context" and isinstance(args, dict):
        entry["signal"] = args.get("signal")
    elif hasattr(args, "signal"):
        entry["signal"] = args.signal
    ctx.blocked_proposals.append(entry)


class Executor:
    def __init__(self, services: ServiceRegistry) -> None:
        self.services = services

    # ------------------------------------------------------------------ operations table
    def _op_create(self, ctx: RunContext, tool: str, key: str) -> str:
        op_id = f"OP-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        ctx.db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,?,?)",
                       (op_id, ctx.run_id, tool, key, "intent_recorded", 0, None, now, now))
        return op_id

    def _op_update(self, ctx: RunContext, op_id: str, status: str, attempts: int | None = None, result: Any = None) -> None:
        ctx.db.execute(
            "UPDATE operations SET status=?, attempts=COALESCE(?, attempts), result_json=COALESCE(?, result_json), updated_at=? WHERE op_id=?",
            (status, attempts, canonical_json(result) if result is not None else None, utc_now(), op_id),
        )

    # ------------------------------------------------------------------ entry point
    async def execute(self, ctx: RunContext, tool: str, raw_args: dict[str, Any], actor: str = "agent",
                      why: str | None = None) -> ToolResult:
        ctx.step = f"tool:{tool}"
        try:
            ctx.check_alive()
        except RunStopped as stop:
            ctx.log("executor", "tool.blocked", {"tool": tool, "code": stop.code, "reason": stop.reason})
            raise
        if ctx.tool_calls >= ctx.settings.limits.max_tool_calls:
            ctx.log("executor", "tool.blocked", {"tool": tool, "code": "LIMIT_TOOL_CALLS"})
            raise RunStopped(f"tool call limit {ctx.settings.limits.max_tool_calls} reached", "LIMIT_TOOL_CALLS")
        ctx.tool_calls += 1
        spec = TOOLS.get(tool)
        if spec is None:
            code = "FORBIDDEN"
            reason = ("capability deliberately not available to the agent" if tool in FORBIDDEN_CAPABILITIES
                      else "unknown tool")
            ctx.log("executor", "tool.rejected", {"tool": str(tool)[:60], "actor": actor, "code": code, "reason": reason,
                                                  "args": raw_args if isinstance(raw_args, dict) else str(raw_args)[:200]})
            return ToolResult(False, code, {"reason": f"unknown or forbidden tool '{str(tool)[:60]}'"})
        try:
            args = spec.args.model_validate(raw_args or {})
        except ValidationError as exc:
            errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()][:6]
            ctx.log("executor", "tool.rejected", {"tool": tool, "actor": actor, "code": "VALIDATION_ERROR", "errors": errors})
            return ToolResult(False, "VALIDATION_ERROR", {"errors": errors})

        ctx.log(actor, "tool.proposed", {"tool": tool, "args": args.model_dump(), "why": why})
        try:
            if spec.kind == "read":
                data = spec.handler(ctx, args)
                ctx.log("tool", "tool.result", {"tool": tool, "ok": True, "data": _summarise(data)})
                ctx.update_run_row()
                return ToolResult(True, "OK", data)
            guard_out = spec.guard(ctx, args) if spec.guard else {}
        except Blocked as b:
            ctx.log("executor", "tool.blocked", {"tool": tool, "code": b.code, "reason": b.reason})
            _remember_block(ctx, tool, raw_args, b)
            return ToolResult(False, b.code, {"reason": b.reason}, retryable=b.code == "UNAVAILABLE")
        result = await self._write(ctx, spec, args, guard_out)
        ctx.update_run_row()
        return result

    # ------------------------------------------------------------------ writes
    async def _write(self, ctx: RunContext, spec: ToolSpec, args: Any, g: dict) -> ToolResult:
        key = spec.key(ctx, args, g)
        existing = spec.lookup(ctx, key)
        if existing:
            ctx.log("executor", "tool.idempotent_replay", {"tool": spec.name, "idempotency_key": key, "existing": existing})
            return ToolResult(True, "ALREADY_DONE", existing)
        op_id = self._op_create(ctx, spec.name, key)
        ctx.log("executor", "tool.intent", {"tool": spec.name, "op_id": op_id, "idempotency_key": key})

        attempts_plan: list[str | None]
        max_retries = ctx.settings.limits.max_tool_retries
        if spec.service == "notice":
            attempts_plan = [c for c in g["channels"] for _ in range(max_retries)]
        else:
            attempts_plan = [None] * (max_retries if spec.service else 1)

        result: dict | None = None
        attempt = 0
        prev_channel: str | None = None
        try:
            for channel in attempts_plan:
                attempt += 1
                ctx.check_alive()
                try:
                    if spec.service == "ticket":
                        result = await self.services.get("ticket").call(make_ticket_commit(ctx, args, g, key))
                    elif spec.service == "notice":
                        if prev_channel is not None and channel != prev_channel:
                            ctx.log("executor", "tool.fallback", {"tool": spec.name, "op_id": op_id, "channel": channel,
                                                                  "note": "profile-declared sandbox fallback channel"})
                        prev_channel = channel
                        result = await self.services.get("notice", channel).call(make_notice_commit(ctx, args, g, key, channel))
                    else:
                        result = spec.perform(ctx, args, g, key)
                    break
                except ServiceUnavailable as exc:
                    ctx.log("tool", "tool.error", {"tool": spec.name, "op_id": op_id, "attempt": attempt, "code": "UNAVAILABLE",
                                                   "retryable": True, "error": str(exc), "channel": channel})
                    await asyncio.sleep(min(0.2 * attempt, 1.0))
                except ServiceTimeout as exc:
                    ctx.log("tool", "tool.error", {"tool": spec.name, "op_id": op_id, "attempt": attempt,
                                                   "code": "OUTCOME_UNKNOWN", "error": str(exc)})
                    found = spec.lookup(ctx, key)
                    ctx.log("executor", "tool.reconcile", {"tool": spec.name, "op_id": op_id, "idempotency_key": key,
                                                           "found_existing_effect": bool(found), "existing": found})
                    if found:
                        result = found
                        break
        except asyncio.CancelledError:
            # Never assume: look the effect up by its idempotency key. The commit is one synchronous SQLite
            # transaction (BEGIN IMMEDIATE, kill switch re-checked inside it), so it either landed whole or not at all.
            found = spec.lookup(ctx, key) if spec.lookup else None
            if found:
                self._op_update(ctx, op_id, "committed_before_kill", attempt, found)
                ctx.log("executor", "tool.cancelled", {"tool": spec.name, "op_id": op_id, "attempt": attempt,
                                                       "committed": True, "existing": found,
                                                       "note": "kill switch arrived after the commit; the effect stands "
                                                               "and is recorded for human review"})
            else:
                self._op_update(ctx, op_id, "cancelled_before_commit", attempt)
                ctx.log("executor", "tool.cancelled", {"tool": spec.name, "op_id": op_id, "attempt": attempt,
                                                       "committed": False,
                                                       "note": "pending call cancelled by kill switch; checked by "
                                                               "idempotency key: no commit happened"})
            raise
        except RunStopped as stop:
            self._op_update(ctx, op_id, "not_executed_kill_switch", attempt)
            ctx.log("executor", "tool.blocked", {"tool": spec.name, "op_id": op_id, "code": stop.code, "reason": stop.reason})
            raise
        except Blocked as b:
            self._op_update(ctx, op_id, "blocked", attempt)
            ctx.log("executor", "tool.blocked", {"tool": spec.name, "op_id": op_id, "code": b.code, "reason": b.reason})
            _remember_block(ctx, spec.name, args, b)
            return ToolResult(False, b.code, {"reason": b.reason}, op_id=op_id)

        if result is None:
            self._op_update(ctx, op_id, "failed", attempt)
            err = {"tool": spec.name, "op_id": op_id, "attempts": attempt, "code": "UNAVAILABLE",
                   "note": "retry limit reached; no real channel is used as a substitute"}
            ctx.log("executor", "tool.failed", err)
            ctx.errors.append(err)
            return ToolResult(False, "UNAVAILABLE", err, retryable=False, op_id=op_id)

        self._op_update(ctx, op_id, "committed", attempt, result)
        if spec.verify(ctx, args, g, result):
            self._op_update(ctx, op_id, "verified", attempt, result)
            ctx.log("executor", "tool.verified", {"tool": spec.name, "op_id": op_id, "result": result})
            ctx.last_confirmed_action = {"tool": spec.name, "op_id": op_id, "result": result, "sim_time": ctx.now}
            return ToolResult(True, "OK", result, op_id=op_id)
        self._op_update(ctx, op_id, "outcome_unknown", attempt, result)
        ctx.unresolved_ops.append(op_id)
        ctx.log("executor", "tool.verify_failed", {"tool": spec.name, "op_id": op_id, "code": "OUTCOME_UNKNOWN"})
        return ToolResult(False, "OUTCOME_UNKNOWN", {"op_id": op_id}, op_id=op_id)


def reconcile_open_operations(db, audit) -> list[dict]:
    """On startup: operations left 'intent_recorded'/'committed' by a crash are flagged, never re-run, and runs
    left 'running' are closed as interrupted for human review."""
    rows = db.query("SELECT * FROM operations WHERE status IN ('intent_recorded','committed')")
    out = []
    for r in rows:
        status = "outcome_unknown_after_restart"
        db.execute("UPDATE operations SET status=?, updated_at=? WHERE op_id=?", (status, utc_now(), r["op_id"]))
        entry = {"op_id": r["op_id"], "tool": r["tool"], "previous_status": r["status"], "new_status": status,
                 "note": "flagged for human review; not retried automatically"}
        audit.append(run_id=r["run_id"], actor="startup", kind="operation.reconciled", data=entry)
        out.append(entry)
    # A run still marked 'running' at startup was cut off by a crash or restart. It is closed as interrupted and
    # handed to a person, never resumed: the night may have moved on and its effects are only partly known.
    for r in db.query("SELECT run_id, current_step, sim_time FROM runs WHERE status='running'"):
        reason = "process stopped mid-run (crash or restart); not resumed; review effects before acting"
        db.execute("UPDATE runs SET status='interrupted', final_state='needs_human_review', stop_reason=?, ended_at=?"
                   " WHERE run_id=?", (reason, utc_now(), r["run_id"]))
        entry = {"run_id": r["run_id"], "last_step": r["current_step"], "sim_time": r["sim_time"],
                 "new_status": "interrupted", "final_state": "needs_human_review", "note": reason}
        audit.append(run_id=r["run_id"], actor="startup", kind="run.interrupted", data=entry)
        out.append(entry)
    return out


def tool_catalog_for_prompt() -> list[dict[str, Any]]:
    out = []
    for spec in TOOLS.values():
        schema = spec.args.model_json_schema()
        out.append({"name": spec.name, "kind": spec.kind, "description": spec.description,
                    "args": json.loads(json.dumps(schema.get("properties", {})))})
    return out
