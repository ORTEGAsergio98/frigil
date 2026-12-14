"""The autonomous run loop.

trigger (each scenario event) -> ingest + validate -> deterministic evaluation (watch) ->
planner proposes -> executor validates/executes/verifies -> ... -> final state + report + trace.

Each run is one asyncio task. The kill switch engages a persisted flag AND cancels the task,
so a pending model call, simulated service call or tick sleep is cancelled, not finished.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import Any

from frigil.agent import data_status
from frigil.agent.executor import Executor, tool_catalog_for_prompt
from frigil.agent.llm import LLMClient
from frigil.agent.observation import build_observation
from frigil.agent.planners import LLMPlanner, Planner, RulesPlanner
from frigil.agent.run_context import RunContext, RunStopped
from frigil.config import Settings
from frigil.domain.policy import PolicyRegistry
from frigil.domain.untrusted import screen_text
from frigil.agent.tools import _visible
from frigil.sandbox.audit import AuditLog, utc_now
from frigil.sandbox.control import KillSwitch
from frigil.sandbox.db import Database
from frigil.sandbox.services import ServiceRegistry
from frigil.scenarios.model import Event, Scenario
from frigil.security import canonical_json, contains_registered_secret, redact, redact_obj

MAX_PLANNER_ROUNDS_PER_EVENT = 6
TERMINAL_PRIORITY = ["needs_human_review", "pending_external_decision", "incident_open", "monitoring_recovery", "observation"]


def _decision_fingerprint(obs: dict[str, Any]) -> str:
    v = obs["verdict"] or {}
    return canonical_json({
        "verdict": v.get("verdict"), "recovered": v.get("recovered"), "ongoing": v.get("ongoing"),
        "alarms": len(obs["alarms"]), "untrusted": len(obs["untrusted_inputs"]),
        "untrusted_findings": sum(len(u["findings"]) for u in obs["untrusted_inputs"]),
        "degraded": v.get("data_quality_degraded"), "policy": obs["policy"]["status"],
        "excluded": obs["data_quality"]["excluded_from_decisions"],
        "signals": sorted(s["sensor_id"] for s in v.get("statistical_signals", [])),
    })


class AgentRunner:
    def __init__(self, settings: Settings, db: Database, registry: PolicyRegistry) -> None:
        self.settings = settings
        self.db = db
        self.audit = AuditLog(db)
        self.kill_switch = KillSwitch(db, self.audit)
        self.registry = registry
        self.tasks: dict[str, asyncio.Task] = {}
        self.contexts: dict[str, RunContext] = {}

    # ------------------------------------------------------------------ setup
    def make_planner(self, name: str) -> Planner:
        if name == "rules":
            return RulesPlanner()
        if name == "llm":
            if not self.settings.llm.priced:
                raise ValueError("the llm planner needs FRIGIL_PRICE_INPUT_PER_MTOK and FRIGIL_PRICE_OUTPUT_PER_MTOK in .env "
                                 "so the per-run cost limit can be enforced")
            return LLMPlanner(LLMClient(self.settings.llm, self.settings.limits.model_timeout_seconds), tool_catalog_for_prompt())
        raise ValueError(f"unknown planner '{name}'")

    def create_run(self, scenario: Scenario, profile_id: str | None, planner_name: str) -> RunContext:
        if self.kill_switch.is_engaged():
            raise RuntimeError("kill switch is engaged; a human must re-arm it before a new run")
        planner = self.make_planner(planner_name)  # fails early (e.g. no API key) before anything is persisted
        pinned = self.registry.get(profile_id)
        if profile_id and pinned is None:
            raise ValueError(f"profile '{profile_id}' is not loaded (missing, or its file was rejected); no run was started")
        run_id = f"run-{utc_now()[:19].replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:6]}"
        ctx = RunContext(run_id=run_id, scenario=scenario, pinned=pinned, planner_name=planner_name,
                         settings=self.settings, db=self.db, audit=self.audit, kill_switch=self.kill_switch)
        ctx.planner = planner  # type: ignore[attr-defined]
        # Simulated clock: first event, else the start of the declared watch window. Wall-clock time is used only
        # for a scenario with neither, so a run with no data never lands outside its own window.
        ctx.now = (scenario.events[0].sim_time if scenario.events
                   else scenario.watch_window[0] if scenario.watch_window else utc_now())
        limits = self.settings.limits
        llm = self.settings.llm
        config = {"limits": limits.__dict__, "tick_seconds": self.settings.tick_seconds,
                  "llm": ({"provider": llm.provider, "model": llm.model, "base_url": llm.base_url, "tier": llm.tier,
                           "reasoning_effort": llm.reasoning_effort or None,
                           "price_usd_per_mtok": [llm.price_input_per_mtok, llm.price_output_per_mtok]}
                          if planner_name == "llm" else None)}
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO runs (run_id, scenario_id, profile_id, profile_version, profile_hash, planner, model, status,"
                " current_step, sim_time, started_at, seed, config_json, cost_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, scenario.scenario_id, profile_id, pinned.profile.version if pinned else None,
                 pinned.sha256 if pinned else None, planner_name, planner.model, "running", "starting", ctx.now,
                 utc_now(), scenario.seed, canonical_json(config),
                 "rules planner: no model cost" if planner_name == "rules" else
                 (f"provider-reported tokens x configured list price; account tier declared as "
                  f"'{self.settings.llm.tier}' (free tier: list-price estimate, not billed)")),
            )
            for u in scenario.units:
                c.execute("INSERT INTO units VALUES (?,?,?,?,?,?)", (run_id, u.unit_id, u.label, u.role, u.circuit_id, u.capacity_doses))
            for l in scenario.lots:
                c.execute("INSERT INTO lots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (run_id, l.lot_id, l.unit_id, l.product, l.expiry, l.doses, l.supply_type, "available", None, None, utc_now()))
            self.audit.append(run_id=run_id, actor="system", kind="run.started", sim_time=ctx.now, step="starting", conn=c, data={
                "scenario": scenario.public_summary(), "planner": planner_name, "model": planner.model,
                "llm": config["llm"],
                "policy": pinned.summary() if pinned else {"status": "missing", "note": "no profile for this site"},
                "limits": limits.__dict__, "lots": [l.__dict__ for l in scenario.lots],
                "units": [u.__dict__ for u in scenario.units],
            })
        self.contexts[run_id] = ctx
        return ctx

    def start(self, ctx: RunContext) -> asyncio.Task:
        task = asyncio.create_task(self.run(ctx), name=ctx.run_id)
        self.tasks[ctx.run_id] = task
        return task

    # ------------------------------------------------------------------ kill switch
    def engage_kill_switch(self, reason: str, actor: str) -> dict:
        state = self.kill_switch.engage(reason, actor)
        cancelled = []
        for run_id, task in list(self.tasks.items()):
            if not task.done():
                ctx = self.contexts.get(run_id)
                if ctx:
                    ctx.stopped = True
                task.cancel()
                cancelled.append(run_id)
        state["cancelled_runs"] = cancelled
        return state

    # ------------------------------------------------------------------ main loop
    async def run(self, ctx: RunContext) -> dict[str, Any]:
        executor = Executor(ServiceRegistry(ctx.scenario.faults, ctx.scenario.service_latency))
        planner: Planner = ctx.planner  # type: ignore[attr-defined]
        last_fp: str | None = None
        final: dict[str, Any]
        try:
            for event in ctx.scenario.events:
                ctx.check_alive()
                trigger = self._ingest(ctx, event)
                await self._refresh_context(ctx, executor)
                ctx.step = "watch:evaluate"
                await executor.execute(ctx, "evaluate_excursion", {"unit_id": ctx.primary_unit}, actor="monitor",
                                       why="new trigger: re-evaluate decision-grade readings")
                obs = build_observation(ctx, trigger)
                fp = _decision_fingerprint(obs)
                if fp != last_fp:
                    last_fp = fp
                    await self._decide(ctx, executor, planner, trigger)
                ctx.update_run_row()
                await asyncio.sleep(self.settings.tick_seconds)
            ctx.step = "finalize"
            window = ctx.scenario.watch_window
            if window:
                # The watch window ends at a declared time, not at the last event received. Move the simulated
                # clock there and re-evaluate once, so a feed that went silent is seen as stale. No reading is added.
                ctx.check_alive()
                if window[1] > (ctx.now or ""):
                    ctx.now = window[1]
                await self._refresh_context(ctx, executor)
                ctx.log("system", "watch.window_closed", {"window_start": window[0], "window_end": window[1],
                                                          "readings_received": len([e for e in ctx.scenario.events if e.kind == "reading"])})
                await executor.execute(ctx, "evaluate_excursion", {"unit_id": ctx.primary_unit}, actor="monitor",
                                       why="end of watch window: re-check data freshness")
            await self._decide(ctx, executor, planner, {"kind": "end_of_watch_window"})
            await self._enforce_required_escalation(ctx, executor)
            summary, ids = await planner.final_summary(ctx, build_observation(ctx, None))
            final_state, reason = self._final_state(ctx)
            report = await executor.execute(ctx, "write_report", {"incident_id": self._main_incident(ctx),
                                                                   "model_summary": summary, "evidence_ids": ids},
                                            actor="agent", why="morning handover report")
            final = self._close(ctx, "completed", final_state, reason, report.data)
        except asyncio.CancelledError:
            final = self._close(ctx, "stopped", "stopped", "kill switch engaged: run task cancelled", None)
        except RunStopped as stop:
            status = "stopped" if stop.code == "KILL_SWITCH_ACTIVE" else "halted_limit"
            final = self._close(ctx, status, "stopped" if status == "stopped" else "needs_human_review", stop.reason, None)
        except Exception as exc:  # unexpected bug: stop safely, keep the trace
            ctx.log("system", "run.error", {"error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            final = self._close(ctx, "error", "needs_human_review", "unexpected error; stopped safely", None)
        return final

    def _ingest(self, ctx: RunContext, event: Event) -> dict[str, Any]:
        ctx.now = event.sim_time if event.sim_time and event.sim_time > (ctx.now or "") else ctx.now
        ctx.step = f"trigger:{event.kind}"
        dup = self.db.query_one("SELECT 1 FROM events WHERE run_id=? AND event_id=?", (ctx.run_id, event.event_id))
        if dup:
            ctx.log("system", "trigger.duplicate_ignored", {"event_id": event.event_id})
            return {"event_id": event.event_id, "kind": event.kind, "duplicate": True}
        payload = redact_obj(event.payload)
        trigger: dict[str, Any] = {"event_id": event.event_id, "kind": event.kind, "sim_time": event.sim_time}
        with self.db.transaction() as c:
            c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                      (ctx.run_id, event.event_id, c.execute("SELECT COUNT(*) FROM events WHERE run_id=?", (ctx.run_id,)).fetchone()[0],
                       event.kind, event.sim_time, canonical_json(payload), utc_now()))
            if event.kind == "reading":
                res = ctx.validator.validate(payload)
                rid = f"R-{event.event_id}"
                c.execute("INSERT INTO readings VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (ctx.run_id, rid, event.event_id, payload.get("unit_id") or ctx.primary_unit, res.sensor_id,
                           payload.get("source_row"), canonical_json(payload),
                           res.ts.isoformat().replace("+00:00", "Z") if res.ts else None,
                           res.value_c, res.quality, json.dumps(res.issues)))
                trigger.update({"reading_id": rid, "raw": {k: payload.get(k) for k in ("sensor_id", "timestamp", "temp", "unit")},
                                "validation": res.as_dict()})
            elif event.kind == "alarm":
                ctx.alarms.append({"event_id": event.event_id, "sim_time": event.sim_time, **payload})
                trigger.update({"alarm": payload})
            elif event.kind == "note":
                screening = screen_text(payload.get("text", ""), event.event_id, payload.get("speakers"))
                ctx.notes.append({"note_id": event.event_id, "source": payload.get("source", "unknown"),
                                  "received": event.sim_time, "text": payload.get("text", ""), "screening": screening})
                trigger.update({"note_source": payload.get("source"), "trust": "untrusted_text",
                                "findings": screening["findings"]})
            ctx.log("system", "trigger.received", trigger, conn=c)
        return trigger

    async def _decide(self, ctx: RunContext, executor: Executor, planner: Planner, trigger: dict) -> None:
        for _ in range(MAX_PLANNER_ROUNDS_PER_EVENT):
            ctx.check_alive()
            ctx.step = "plan"
            obs = build_observation(ctx, trigger)
            out = await planner.propose(ctx, obs)
            ctx.log("planner", "planner.proposal", {"planner": planner.name, "note": out.note,
                                                    "actions": [{"tool": a.tool, "args": a.args, "why": a.why} for a in out.actions]})
            if not out.actions:
                return
            for action in out.actions:
                await executor.execute(ctx, action.tool, action.args, actor="agent", why=action.why)
        ctx.log("system", "planner.round_limit", {"limit": MAX_PLANNER_ROUNDS_PER_EVENT})

    def _main_incident(self, ctx: RunContext) -> str | None:
        for kind in ("excursion", "data_quality", "reported_event", "security_review"):
            if kind in ctx.incidents:
                return ctx.incidents[kind]
        return None

    def _final_state(self, ctx: RunContext) -> tuple[str, str]:
        rows = self.db.query("SELECT kind, status FROM incidents WHERE run_id=?", (ctx.run_id,))
        if ctx.planner_unavailable:
            return "needs_human_review", "planner model unavailable or returned invalid output; no actions were invented"
        # Not enough telemetry to conclude anything: never end as if the night was quiet.
        ds = data_status.assess(ctx)
        if ds["status"] == "no_readings":
            return "needs_human_review", ds["detail"]
        if ctx.policy_ready and ds["status"] in ("all_rejected", "stale"):
            return "needs_human_review", ds["detail"]
        if not ctx.policy_ready:
            if any(r["kind"] == "reported_event" for r in rows):
                return "pending_local_policy", "no approved profile; policy-dependent actions blocked"
            if any(r["status"] == "needs_human_review" for r in rows):
                return "needs_human_review", "flagged content awaiting review; no approved profile"
            signals = self.db.query("SELECT source FROM flags WHERE run_id=? AND kind='statistical_signal'", (ctx.run_id,))
            if signals:
                return "policy_unknown", ("no approved profile and no alarm: rising trend recorded as a statistical signal "
                                          "(inspection suggested, not an excursion); site context requested once")
            return "policy_unknown", "no approved profile; no alarm, no rejected readings and no statistical signal"
        if ctx.unresolved_ops:
            return "needs_human_review", "operations with uncertain outcome"
        gap = self._planner_gap(ctx, rows)
        if gap:
            return "needs_human_review", gap
        statuses = {r["status"] for r in rows}
        for s in TERMINAL_PRIORITY:
            if s in statuses:
                if s == "incident_open" and ctx.errors:
                    return "needs_human_review", "incident open and a dependency failed"
                return s, f"highest incident status: {s}"
        return "no_incident", "readings stayed within the profile range; nothing to escalate"

    def _missing_escalation(self, ctx: RunContext) -> list[tuple[str, dict]]:
        """Policy-required escalation still missing for an open excursion: the ticket and the on-duty alert."""
        if not ctx.policy_ready:
            return []
        inc = self.db.query_one("SELECT incident_id, status FROM incidents WHERE run_id=? AND kind='excursion'", (ctx.run_id,))
        if not inc or inc["status"] == "observation":
            return []
        iid = inc["incident_id"]
        missing: list[tuple[str, dict]] = []
        if not self.db.query_one("SELECT 1 FROM tickets WHERE run_id=? AND incident_id=?", (ctx.run_id, iid)):
            verdict = (ctx.verdicts.get(ctx.primary_unit) or {}).get("verdict")
            missing.append(("create_ticket", {
                "incident_id": iid, "category": "cold_chain_excursion",
                "priority": "P1" if verdict == "quarantine_required" else "P2",
                "summary": "Cold-chain excursion incident required escalation that the planner did not raise; "
                           "opened by the executor because the profile requires a ticket. Decision on use/disposal is human."}))
        if not self.db.query_one("SELECT 1 FROM notices WHERE run_id=? AND incident_id=? AND template='excursion_alert'",
                                 (ctx.run_id, iid)):
            missing.append(("send_notice", {"incident_id": iid, "template": "excursion_alert"}))
        return missing

    async def _refresh_context(self, ctx: RunContext, executor: Executor) -> None:
        """A door, power or controller signal read earlier may have new entries by now (for example a controller
        message logged after the first read). Re-read it so the diagnosis never rests on a stale snapshot."""
        keys = {"door": ("open_intervals", "from"), "power": ("outages", "from"), "equipment": ("events", "ts")}
        for signal, (field_name, ts_key) in keys.items():
            seen = ctx.context_read.get(signal)
            source = (ctx.scenario.context or {}).get(signal)
            if seen is None or not source:
                continue
            visible = _visible(source.get(field_name, []), ts_key, ctx.now)
            if len(visible) != len(seen.get(field_name, [])):
                ctx.log("system", "context.changed_since_read", {"signal": signal, "entries_before": len(seen.get(field_name, [])),
                                                                 "entries_now": len(visible)})
                await executor.execute(ctx, "read_context", {"unit_id": ctx.primary_unit, "signal": signal},
                                       actor="monitor", why=f"{signal} has new entries since it was last read")

    async def _enforce_required_escalation(self, ctx: RunContext, executor: Executor) -> None:
        """A night with an open excursion cannot end without a ticket and an alert to the on-duty role.
        If the planner left either undone, the executor performs it under the same guards, and logs that it did."""
        for tool, args in self._missing_escalation(ctx):
            ctx.check_alive()
            ctx.log("system", "required_step.missing", {"tool": tool, "incident_id": args["incident_id"],
                                                        "note": "policy-required escalation not proposed by the planner"})
            await executor.execute(ctx, tool, args, actor="monitor", why="policy-required escalation missing at close")

    def _planner_gap(self, ctx: RunContext, incidents: list[dict]) -> str | None:
        """Cross-check the planner's work against the deterministic evaluation. Nothing is executed here:
        if the planner left a policy-required step undone, the run must not end looking resolved."""
        verdict = (ctx.verdicts.get(ctx.primary_unit) or {}).get("verdict")
        kinds = {r["kind"] for r in incidents}
        if verdict in ("incident", "quarantine_required") and "excursion" not in kinds:
            return f"deterministic verdict '{verdict}' but the planner opened no excursion incident"
        if verdict in ("uncertain", "insufficient_data") and not kinds & {"excursion", "data_quality"}:
            return f"deterministic verdict '{verdict}' but the planner opened no incident"
        if verdict == "quarantine_required":
            free = self.db.query("SELECT lot_id FROM lots WHERE run_id=? AND unit_id=? AND state='available'",
                                 (ctx.run_id, ctx.primary_unit))
            if free:
                return f"policy requires quarantine but lots {[l['lot_id'] for l in free]} were not quarantined"
        still_missing = [t for t, _ in self._missing_escalation(ctx)]
        if still_missing:
            return f"open excursion without required escalation ({', '.join(still_missing)})"
        findings = sum(len(n["screening"]["findings"]) for n in ctx.notes)
        if findings and "security_review" not in kinds:
            return "untrusted input had findings but no security review was opened"
        return None

    def _close(self, ctx: RunContext, status: str, final_state: str, reason: str, report: dict | None) -> dict[str, Any]:
        ctx.step = "done"
        ops = self.db.query("SELECT op_id, tool, status FROM operations WHERE run_id=? AND status NOT IN ('verified')", (ctx.run_id,))
        summary = {
            "status": status, "final_state": final_state, "reason": reason,
            "last_confirmed_action": ctx.last_confirmed_action, "non_verified_operations": ops,
            "model_calls": ctx.model_calls, "tool_calls": ctx.tool_calls, "input_tokens": ctx.input_tokens,
            "output_tokens": ctx.output_tokens, "cost_usd": round(ctx.cost_usd, 6), "report": report,
            "elapsed_seconds": round(ctx.elapsed_seconds(), 2),
        }
        kind = "run.stopped" if status == "stopped" else "run.finished"
        if status == "stopped":
            summary["note"] = "No automatic resume, compensation or rollback. Confirmed effects remain; see non_verified_operations."
        ctx.log("system", kind, summary)
        self.db.execute("UPDATE runs SET status=?, final_state=?, stop_reason=?, ended_at=?, current_step=? WHERE run_id=?",
                        (status, final_state, reason, utc_now(), "done", ctx.run_id))
        ctx.update_run_row()
        self.export_trace(ctx.run_id)
        return summary

    # ------------------------------------------------------------------ trace export
    def export_trace(self, run_id: str, directory: Path | None = None) -> Path:
        run = self.db.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if directory is None:
            directory = self.settings.traces_dir
            if (run["planner"] or "").startswith("llm"):
                directory = directory / "llm"  # real hosted-model runs are kept apart from rules runs
        directory.mkdir(parents=True, exist_ok=True)
        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", str(run["scenario_id"]))[:80]  # valid on Windows too
        path = directory / f"{run_id}_{safe_sid}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"record": "run", **redact_obj(run)}, default=str) + "\n")
            for e in self.audit.entries(run_id):
                fh.write(json.dumps({"record": "audit", **redact_obj(e)}, default=str) + "\n")
        text = path.read_text(encoding="utf-8")
        if contains_registered_secret(text):  # defence in depth: never leave a key in a trace file
            path.write_text(redact(text), encoding="utf-8")
        return path
