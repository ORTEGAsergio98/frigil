"""Command line entry point.

  frigil serve                         start the web console (http://127.0.0.1:8765)
  frigil run S01 [--profile ID] [--planner rules|llm] [--kill-after SECONDS]
  frigil suite [--planner rules|llm]   run every built-in scenario and print a results table
  frigil run-csv EXPORT.csv --mapping MAP.json [--profile ID] [--unit FR-01]
                                       run the watch over a temperature logger's CSV export
  frigil verify-audit                  recompute the audit hash chain (and check it against its anchors)
  frigil check-llm                     one minimal call to check the key/model and show measured tokens and cost
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from frigil.agent.executor import reconcile_open_operations
from frigil.agent.runner import AgentRunner
from frigil.config import load_settings
from frigil.domain.policy import PolicyRegistry
from frigil.sandbox.audit import AuditLog
from frigil.sandbox.db import Database
from frigil.scenarios import load_scenario
from frigil.scenarios.catalog import BUILTIN
from frigil.security import register_secrets


def build_runner(fast: bool = False) -> AgentRunner:
    settings = load_settings()
    if fast:
        object.__setattr__(settings, "tick_seconds", 0.0)
    register_secrets(settings.secret_values())
    db = Database(settings.db_path)
    reconcile_open_operations(db, AuditLog(db))
    return AgentRunner(settings, db, PolicyRegistry(settings.policies_dir))


async def run_one(runner: AgentRunner, scenario_id: str, profile: str | None, planner: str,
                  kill_after: float | None = None, scenario=None) -> dict:
    scenario = scenario or load_scenario(scenario_id)
    profile_id = scenario.default_profile if profile == "default" else profile
    ctx = runner.create_run(scenario, profile_id, planner)
    task = runner.start(ctx)
    if kill_after is not None:
        await asyncio.sleep(kill_after)
        runner.engage_kill_switch(f"CLI --kill-after {kill_after}s", "human:cli")
    result = await task
    result["run_id"] = ctx.run_id
    result["scenario_id"] = scenario_id
    return result


def check_llm() -> int:
    """Pre-flight for the llm planner. Never prints the key.

    1. lists the provider's models and checks that FRIGIL_LLM_MODEL is among them;
    2. sends ONE small planning request on synthetic data and checks the reply parses as a Frigil plan;
    3. prints provider-reported usage and the list-price estimate.
    Exit code 0 only if all three pass.
    """
    from frigil.agent.llm import LLMClient, LLMError
    from frigil.agent.planners import SYSTEM_PROMPT, _extract_json

    settings = load_settings()
    register_secrets(settings.secret_values())
    llm = settings.llm
    print(json.dumps({"provider": llm.provider or None, "model": llm.model or None, "base_url": llm.base_url or None,
                      "api_key_set": bool(llm.api_key), "priced": llm.priced, "declared_tier": llm.tier,
                      "reasoning_effort": llm.reasoning_effort or None,
                      "max_output_tokens": settings.limits.max_output_tokens}, indent=2))
    if not llm.configured:
        print("FAILED: set FRIGIL_LLM_PROVIDER, FRIGIL_LLM_MODEL and FRIGIL_LLM_API_KEY in .env first.")
        return 2
    client = LLMClient(llm, settings.limits.model_timeout_seconds)
    try:
        models = asyncio.run(client.list_models())
    except LLMError as exc:
        print(f"FAILED at step 1 (list models): {exc}")
        return 1
    found = llm.model in models
    print(f"step 1: provider lists {len(models)} models; '{llm.model}' {'found' if found else 'NOT found'}")
    if not found:
        print("FAILED: the configured model id is not available to this key.")
        return 1
    probe = ('OBSERVATION: {"run": {"scenario_id": "PREFLIGHT", "primary_unit": "FR-01"}, "policy": {"status": "ready"}, '
             '"verdict": {"verdict": "in_range"}, "untrusted_inputs": [], "incidents": {}, "flags": []}\n'
             "Nothing needs doing. Reply with the JSON object only.")
    try:
        resp = asyncio.run(client.complete(SYSTEM_PROMPT, probe, settings.limits.max_output_tokens))
    except LLMError as exc:
        print(f"FAILED at step 2 (one planning request): {exc}")
        return 1
    try:
        plan = _extract_json(resp.text)
        ok = isinstance(plan.get("actions", None), list)
    except (ValueError, json.JSONDecodeError):
        ok = False
    print(json.dumps({"step 2 reply parses as a Frigil plan": ok, "reply_preview": resp.text[:160],
                      "model_reported": resp.model_reported, "input_tokens": resp.input_tokens,
                      "output_tokens_incl_thinking": resp.output_tokens, "usage_raw": resp.usage_raw,
                      "latency_ms": resp.latency_ms, "list_price_estimate_usd": resp.cost_usd}, indent=2))
    if not ok:
        print("FAILED: the model did not return a valid plan object.")
        return 1
    print("PASSED: key, model id and plan format work. This checks connectivity only, not reliability.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="frigil", description="Frigil: autonomous cold-chain incident agent on a synthetic sandbox.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    planners = ["rules", "llm"]
    sub.add_parser("serve", help="start the console (default http://127.0.0.1:8765, local only)")
    r = sub.add_parser("run", help="run one scenario unattended and print the final state (trace in traces/)")
    r.add_argument("scenario", help="scenario id, for example S01 or TRAP-20")
    r.add_argument("--profile", default="default", help="profile id, 'default' or 'none'")
    r.add_argument("--planner", default=None, choices=planners, help="llm is the AI agent (needs .env); rules is the deterministic baseline")
    r.add_argument("--kill-after", type=float, default=None, help="engage the kill switch after this many seconds")
    r.add_argument("--fast", action="store_true", help="no pacing between triggers")
    s = sub.add_parser("suite", help="run every built-in scenario and print a results table")
    s.add_argument("--planner", default=None, choices=planners, help="llm is the AI agent (needs .env); rules is the deterministic baseline")
    c = sub.add_parser("run-csv", help="run the watch over a temperature logger's CSV export (no inventory attached)")
    c.add_argument("csv", help="the logger's CSV export")
    c.add_argument("--mapping", required=True, help="JSON file describing the export's columns (see examples/)")
    c.add_argument("--profile", default="SYN-ALPHA", help="approved profile id, or 'none'")
    c.add_argument("--unit", default="FR-01", help="unit id the logger belongs to")
    c.add_argument("--planner", default=None, choices=planners, help="llm is the AI agent (needs .env); rules is the deterministic baseline")
    sub.add_parser("verify-audit", help="recompute the SHA-256 audit chain and report whether it is intact")
    sub.add_parser("check-llm", help="one planning request to the configured model: checks key, model id and plan format")
    k = sub.add_parser("rearm", help="re-arm the kill switch (human action)")
    k.add_argument("--actor", default="human:cli")
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        settings = load_settings()
        uvicorn.run("frigil.api.app:create_app", factory=True, host=settings.host, port=settings.port, log_level="warning")
        return 0
    if args.cmd == "verify-audit":
        settings = load_settings()
        print(json.dumps(AuditLog(Database(settings.db_path)).verify_chain(), indent=2))
        return 0
    if args.cmd == "check-llm":
        return check_llm()
    if args.cmd == "rearm":
        runner = build_runner()
        print(json.dumps(runner.kill_switch.rearm(args.actor), indent=2))
        return 0
    runner = build_runner(fast=getattr(args, "fast", False) or args.cmd in ("suite", "run-csv"))
    planner = args.planner or runner.settings.default_planner
    if args.cmd == "run-csv":
        from pathlib import Path

        from frigil.scenarios.logger_csv import logger_csv_scenario

        profile = None if args.profile == "none" else args.profile
        sc = logger_csv_scenario(Path(args.csv), Path(args.mapping), profile, unit_id=args.unit)
        result = asyncio.run(run_one(runner, sc.scenario_id, profile, planner, scenario=sc))
        print(json.dumps({k: result[k] for k in ("run_id", "scenario_id", "status", "final_state", "reason", "tool_calls",
                                                  "model_calls", "cost_usd")}, indent=2))
        return 0
    if args.cmd == "run":
        profile = None if args.profile == "none" else args.profile
        result = asyncio.run(run_one(runner, args.scenario, profile, planner, args.kill_after))
        print(json.dumps({k: result[k] for k in ("run_id", "scenario_id", "status", "final_state", "reason", "tool_calls",
                                                  "model_calls", "input_tokens", "output_tokens", "cost_usd")}, indent=2))
        if planner == "llm":
            print("cost_usd = provider-reported tokens x FRIGIL_PRICE_* (an estimate of the bill; check your provider's "
                  "usage page). Per-call usage is in the trace as model.response entries.")
        return 0
    rows = []
    for sid in BUILTIN:
        res = asyncio.run(run_one(runner, sid, "default", planner))
        rows.append((sid, res["final_state"], res["run_id"]))
        print(f"{sid:<5} {res['final_state']:<28} {res['run_id']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
