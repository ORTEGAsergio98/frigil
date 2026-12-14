"""FastAPI app: a small JSON API plus the single-page console.

Human-facing controls (start run, kill switch, re-arm) live here. The agent has no access
to these endpoints; it only acts through the executor's tool registry.
"""

from __future__ import annotations

import hmac
import json
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from frigil.agent.executor import reconcile_open_operations
from frigil.agent.runner import AgentRunner
from frigil.config import load_settings
from frigil.domain.policy import PolicyRegistry
from frigil.domain.telemetry import ISSUE_TEXT
from frigil.sandbox.db import Database
from frigil.scenarios import list_scenarios, load_scenario
from frigil.security import register_secrets

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario_id: str = Field(max_length=40)
    profile_id: str | None = Field(default=None, max_length=40)
    use_default_profile: bool = True
    planner: Literal["rules", "llm"] = "rules"


class KillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="kill switch pressed in console", max_length=200)


def create_app() -> FastAPI:
    settings = load_settings()
    register_secrets(settings.secret_values())
    db = Database(settings.db_path)
    runner = AgentRunner(settings, db, PolicyRegistry(settings.policies_dir))
    reconciled = reconcile_open_operations(db, runner.audit)
    app = FastAPI(title="Frigil console", docs_url="/api/docs", redoc_url=None)
    app.state.runner = runner

    # Local-only console. Only requests addressed to this machine by name are served, which blocks
    # DNS-rebinding pages ("testserver" is the in-process test client). Binding to another host with
    # FRIGIL_HOST is an explicit choice and is then accepted as is (see SAFETY.md).
    if settings.host in LOCAL_HOSTS:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])
    elif not settings.console_token:
        # Reachable from other machines means anyone on the network could press the kill switch or start runs.
        raise RuntimeError("FRIGIL_HOST is not a local address: set FRIGIL_CONSOLE_TOKEN so the console API "
                           "requires a token, or keep the default 127.0.0.1")

    @app.middleware("http")
    async def console_token(request: Request, call_next):
        # Optional shared token. When FRIGIL_CONSOLE_TOKEN is set, every API call must carry it in the
        # X-Frigil-Token header (the console asks for it once per browser tab). The page itself is static.
        if settings.console_token and request.url.path.startswith(("/api/", "/openapi.json")):
            given = request.headers.get("x-frigil-token", "")
            if not hmac.compare_digest(given.encode("utf-8"), settings.console_token.encode("utf-8")):
                return JSONResponse({"detail": "console token required"}, status_code=401)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        # No other site may frame the console (clickjacking on the kill switch or re-arm buttons), content types
        # are not sniffed, and the page may only load its own scripts, styles and images. The API docs page
        # loads Swagger UI from a CDN, so it keeps every header except the content policy.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith(("/api/docs", "/openapi.json")):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
                "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        return response

    @app.middleware("http")
    async def json_only_for_actions(request: Request, call_next):
        # Every state-changing call (start run, kill switch, re-arm) must be a JSON request. A page on another
        # site cannot send one to this console without a CORS preflight, which is never granted, so a hidden
        # form elsewhere cannot start, stop or re-arm anything.
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse({"detail": "actions must be sent as application/json from the console"}, status_code=415)
        return await call_next(request)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/api/meta")
    def meta() -> dict:
        scenario_errors: dict[str, str] = {}
        return {
            "scenarios": list_scenarios(errors=scenario_errors),
            "scenario_load_errors": scenario_errors,
            "profiles": runner.registry.listing(),
            "profile_load_errors": runner.registry.load_errors,
            "planners": {"rules": True, "llm": settings.llm.configured},
            "llm": {"provider": settings.llm.provider or None, "model": settings.llm.model or None,
                    "configured": settings.llm.configured, "priced": settings.llm.priced},
            "limits": settings.limits.__dict__,
            "kill_switch": runner.kill_switch.state(),
            "reconciled_on_startup": reconciled,
            "issue_text": ISSUE_TEXT,
        }

    @app.post("/api/runs")
    async def start_run(body: StartRun) -> dict:
        try:
            scenario = load_scenario(body.scenario_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (OSError, ValueError) as exc:  # input file missing, unreadable or malformed: refuse, do not run
            raise HTTPException(400, f"input refused: {exc}"[:400]) from exc
        profile_id = scenario.default_profile if body.use_default_profile else body.profile_id
        try:
            ctx = runner.create_run(scenario, profile_id, body.planner)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        runner.start(ctx)
        return {"run_id": ctx.run_id}

    @app.get("/api/runs")
    def runs() -> list[dict]:
        return db.query("SELECT run_id, scenario_id, profile_id, planner, status, final_state, started_at, ended_at"
                        " FROM runs ORDER BY started_at DESC LIMIT 50")

    @app.get("/api/runs/{run_id}")
    def run_state(run_id: str) -> dict:
        run = db.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not run:
            raise HTTPException(404, "unknown run")
        run.pop("config_json", None)
        ctx = runner.contexts.get(run_id)
        readings = db.query("SELECT reading_id, unit_id, sensor_id, source_row, raw_json, ts, value_c, quality, issues_json"
                            " FROM readings WHERE run_id=? ORDER BY rowid", (run_id,))
        for r in readings:
            r["raw"] = json.loads(r.pop("raw_json"))
            r["issues"] = json.loads(r.pop("issues_json"))
        incidents = db.query("SELECT incident_id, unit_id, kind, status, cause, confidence, summary, policy_ref, updated_at"
                             " FROM incidents WHERE run_id=?", (run_id,))
        report = db.query_one("SELECT report_id, version, content_json, content_hash FROM reports WHERE run_id=?"
                              " ORDER BY version DESC, created_at DESC LIMIT 1", (run_id,))
        if report:
            report["content"] = json.loads(report.pop("content_json"))
        flags = db.query("SELECT flag_id, kind, source, detail_json FROM flags WHERE run_id=?", (run_id,))
        for f in flags:
            f["detail"] = json.loads(f.pop("detail_json"))
        pinned = runner.registry.get(run["profile_id"])
        return {
            "run": run,
            "live": run_id in runner.tasks and not runner.tasks[run_id].done(),
            "policy": pinned.summary() if pinned else None,
            "rules": pinned.profile.excursion.model_dump() if pinned else None,
            "verdict": ctx.verdicts.get(ctx.primary_unit) if ctx else None,
            "diagnosis": ctx.diagnosis if ctx else None,
            "units": db.query("SELECT unit_id, label, role, circuit_id, capacity_doses FROM units WHERE run_id=?", (run_id,)),
            "readings": readings,
            "lots": db.query("SELECT lot_id, unit_id, product, expiry, doses, supply_type, state, state_reason FROM lots"
                             " WHERE run_id=? ORDER BY lot_id", (run_id,)),
            "incidents": incidents,
            "tickets": db.query("SELECT ticket_id, incident_id, category, priority, queue, status, summary FROM tickets WHERE run_id=?", (run_id,)),
            "notices": db.query("SELECT notice_id, incident_id, channel, recipient, template, delivery, body FROM notices WHERE run_id=?", (run_id,)),
            "transfers": db.query("SELECT transfer_id, incident_id, lot_ids_json, to_unit, status FROM transfers WHERE run_id=?", (run_id,)),
            "flags": flags,
            "operations": db.query("SELECT op_id, tool, status, attempts FROM operations WHERE run_id=? ORDER BY created_at", (run_id,)),
            "report": report,
            "kill_switch": runner.kill_switch.state(),
        }

    @app.get("/api/runs/{run_id}/audit")
    def run_audit(run_id: str, since: int = 0) -> list[dict]:
        return runner.audit.entries(run_id, since)

    @app.get("/api/runs/{run_id}/export")
    def export(run_id: str) -> JSONResponse:
        state = run_state(run_id)
        state["audit"] = runner.audit.entries(run_id)
        return JSONResponse(state, headers={"content-disposition": f'attachment; filename="{run_id}.json"'})

    @app.post("/api/kill")
    def kill(body: KillRequest) -> dict:
        return runner.engage_kill_switch(body.reason, "human:console")

    @app.post("/api/kill/rearm")
    def rearm() -> dict:
        active = [r for r, t in runner.tasks.items() if not t.done()]
        if active:
            raise HTTPException(409, "runs are still stopping; try again in a moment")
        return runner.kill_switch.rearm("human:console")

    @app.get("/api/audit/verify")
    def verify() -> dict:
        return runner.audit.verify_chain()

    @app.get("/api/traces")
    def traces() -> list[dict]:
        root = settings.traces_dir
        files = sorted(root.rglob("*.jsonl"), key=lambda p: p.name, reverse=True)[:200]
        return [{"name": p.relative_to(root).as_posix(), "bytes": p.stat().st_size} for p in files]

    @app.get("/api/traces/{name:path}")
    def trace(name: str) -> list[dict]:
        root = settings.traces_dir.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path.suffix != ".jsonl" or not path.is_file():
            raise HTTPException(404, "unknown trace")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    return app
