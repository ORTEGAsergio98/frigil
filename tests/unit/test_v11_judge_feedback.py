"""v1.1: one test per point raised in the Agentware 2026 judges' feedback."""

import asyncio
import dataclasses
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from frigil.agent import tools
from frigil.agent.executor import reconcile_open_operations
from frigil.agent.llm import LLMClient
from frigil.agent.report import build_report, reserved_judgements
from frigil.config import PROJECT_ROOT, LLMSettings
from frigil.sandbox.audit import AuditLog
from frigil.sandbox.services import SimulatedService
from frigil.scenarios import load_scenario
from frigil.scenarios.logger_csv import logger_csv_scenario
from frigil.scenarios.model import Event

from test_agent_runs import lots, run

EXAMPLES = PROJECT_ROOT / "examples"


# ------------------------------------------------------------------ 1. notice and ticket wording
def test_notices_and_tickets_state_the_real_lot_state(runner):
    ctx, _ = run(runner, "S03")  # SYN-ALPHA: an incident, but no quarantine
    assert set(lots(runner, ctx).values()) == {"available"}
    texts = [r["body"] for r in runner.db.query("SELECT body FROM notices WHERE run_id=?", (ctx.run_id,))]
    texts += [r["summary"] for r in runner.db.query("SELECT summary FROM tickets WHERE run_id=?", (ctx.run_id,))]
    assert texts
    for t in texts:
        assert not tools._HOLD_CLAIM.search(t.replace("No lots are held", "")), t
        assert "Affected lots are held" not in t and "remain held" not in t.lower(), t
        assert "No lots are held" in t, t


def test_a_ticket_that_claims_a_hold_that_did_not_happen_is_refused(runner):
    ctx, _ = run(runner, "S03")
    iid = runner.db.query_one("SELECT incident_id FROM incidents WHERE run_id=? AND kind='excursion'", (ctx.run_id,))["incident_id"]
    args = tools.TicketArgs(incident_id=iid, category="cold_chain_excursion", priority="P2",
                            summary="Excursion confirmed. All affected lots are held in quarantine.")
    with pytest.raises(tools.Blocked) as exc:
        tools.guard_ticket(ctx, args)
    assert exc.value.code == "VALIDATION_ERROR"


# ------------------------------------------------------------------ 2. summaries may not judge product use
@pytest.mark.parametrize("text", ["Stock is safe to use.", "The vaccines remain viable.", "Lots can be released now.",
                                  "No impact on potency is expected.", "The stock should be discarded."])
def test_summary_judging_product_use_is_rejected(runner, text):
    ctx, _ = run(runner, "S01")
    rep = build_report(ctx, None, text, [])
    assert not rep["model_summary"]["accepted"]
    assert "reserved for a person" in rep["model_summary"]["rejection_reason"]


def test_summary_naming_the_human_decision_is_still_accepted():
    assert not reserved_judgements("Use, release or disposal is a decision for the responsible pharmacist.")
    assert not reserved_judgements("The pharmacist decides whether the lots can be used.")


# ------------------------------------------------------------------ 3. audit head anchored outside the database
def _deletes_allowed(db):
    db.execute("DROP TRIGGER IF EXISTS audit_no_delete")
    db.execute("DROP TRIGGER IF EXISTS audit_no_update")


def test_deleting_the_newest_audit_rows_is_detected(runner):
    run(runner, "S01")
    audit = AuditLog(runner.db)
    assert audit.verify_chain()["ok"] and audit.verify_chain()["anchors_checked"] > 0
    _deletes_allowed(runner.db)
    top = runner.db.query_one("SELECT MAX(seq) m FROM audit")["m"]
    runner.db.execute("DELETE FROM audit WHERE seq > ?", (top - 3,))
    v = audit.verify_chain()
    assert not v["ok"] and "missing" in v["anchor_problems"][0]


def test_rewriting_and_rehashing_the_chain_is_detected(runner):
    from frigil.sandbox.audit import GENESIS, _entry_hash

    run(runner, "S01")
    _deletes_allowed(runner.db)
    rows = runner.db.query("SELECT * FROM audit ORDER BY seq")
    prev = GENESIS
    for r in rows:  # an attacker with database access rewrites one entry and recomputes every hash after it
        data = json.loads(r["data_json"])
        if r["kind"] == "effect.ticket":
            data["queue"] = "attacker-queue"
        entry = {k: r[k] for k in ("run_id", "at", "sim_time", "actor", "kind", "step")} | {"data": data}
        h = _entry_hash(prev, entry)
        runner.db.execute("UPDATE audit SET data_json=?, prev_hash=?, hash=? WHERE seq=?",
                          (json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False), prev, h, r["seq"]))
        prev = h
    v = AuditLog(runner.db).verify_chain()
    assert not v["ok"] and any("no longer matches" in p for p in v["anchor_problems"])


def test_anchor_file_with_hmac_cannot_be_forged_without_the_key(runner, tmp_path):
    anchors = tmp_path / "anchors.jsonl"
    keyed = AuditLog(runner.db, anchor_path=anchors, anchor_key="k-test")
    keyed.append(run_id=None, actor="test", kind="test.entry", data={})
    assert keyed.verify_chain()["ok"] and keyed.verify_chain()["anchor_hmac"]
    anchors.write_text(anchors.read_text() + json.dumps({"seq": 1, "hash": "0" * 64}) + "\n")
    v = keyed.verify_chain()
    assert not v["ok"] and "HMAC" in v["anchor_problems"][0]


# ------------------------------------------------------------------ 4. paging and ticket are required
def test_an_excursion_cannot_close_without_ticket_and_alert(runner):
    ctx0, _ = run(runner, "S01")
    inc = runner.db.query_one("SELECT cause, confidence FROM incidents WHERE run_id=? AND kind='excursion'", (ctx0.run_id,))
    lazy = json.dumps({"actions": [{"tool": "upsert_incident", "args": {
        "unit_id": "FR-01", "kind": "excursion", "status": "incident_open", "cause": inc["cause"],
        "confidence": inc["confidence"], "summary": "Out-of-range episode.", "evidence_ids": []}}]})
    from frigil.agent.executor import tool_catalog_for_prompt
    from frigil.agent.llm import LLMResponse
    from frigil.agent.planners import LLMPlanner

    class Lazy:  # opens the incident once, then never escalates
        settings = type("S", (), {"model": "fake-model"})()

        async def complete(self, system, user, max_tokens):
            text = '{"actions": []}' if "-EXC" in user else lazy
            return LLMResponse(text, 1000, 100, 0.001, 5)

    sc = load_scenario("S01")
    ctx = runner.create_run(sc, sc.default_profile, "rules")
    ctx.planner = LLMPlanner(Lazy(), tool_catalog_for_prompt())
    result = asyncio.run(runner.run(ctx))
    entries = runner.audit.entries(ctx.run_id)
    kinds = [e["kind"] for e in entries]
    assert "required_step.missing" in kinds, (result, [(e["kind"], str(e["data"])[:160]) for e in entries
                                                        if e["kind"] in ("tool.rejected", "tool.blocked", "tool.result")][:12])
    iid = runner.db.query_one("SELECT incident_id FROM incidents WHERE run_id=? AND kind='excursion'", (ctx.run_id,))["incident_id"]
    assert runner.db.query("SELECT 1 FROM tickets WHERE run_id=? AND incident_id=?", (ctx.run_id, iid))
    assert runner.db.query("SELECT 1 FROM notices WHERE run_id=? AND template='excursion_alert'", (ctx.run_id,))


# ------------------------------------------------------------------ 5. crash recovery
def test_a_run_cut_off_by_a_crash_is_closed_for_human_review(runner):
    sc = load_scenario("S01")
    ctx = runner.create_run(sc, sc.default_profile, "rules")  # created, never finished: as after a crash
    out = reconcile_open_operations(runner.db, runner.audit)
    row = runner.db.query_one("SELECT status, final_state FROM runs WHERE run_id=?", (ctx.run_id,))
    assert row["status"] == "interrupted" and row["final_state"] == "needs_human_review"
    assert any(e.get("new_status") == "interrupted" for e in out)
    assert "run.interrupted" in [e["kind"] for e in runner.audit.entries(ctx.run_id)]


# ------------------------------------------------------------------ 6. cancellation around the commit
def test_kill_after_commit_is_recorded_as_committed_not_as_cancelled(runner, monkeypatch):
    original = SimulatedService.call

    async def commit_then_wait(self, commit):
        if self.name != "ticket":
            return await original(self, commit)
        result = commit()
        await asyncio.sleep(5)  # the response is slow to come back, and the kill switch lands here
        return result

    monkeypatch.setattr(SimulatedService, "call", commit_then_wait)
    sc = load_scenario("S01")
    ctx = runner.create_run(sc, sc.default_profile, "rules")

    async def scenario():
        task = runner.start(ctx)
        for _ in range(500):
            await asyncio.sleep(0.02)
            if runner.db.query("SELECT 1 FROM tickets WHERE run_id=?", (ctx.run_id,)):
                break
        runner.engage_kill_switch("test", "human:test")
        return await task

    result = asyncio.run(scenario())
    runner.kill_switch.rearm("human:test")
    assert result["final_state"] == "stopped"
    op = runner.db.query_one("SELECT status FROM operations WHERE run_id=? AND tool='create_ticket'", (ctx.run_id,))
    assert op["status"] == "committed_before_kill"


# ------------------------------------------------------------------ 7. budget enforced before spending
def test_a_call_that_could_cross_the_budget_is_not_sent(runner):
    class Pricey:
        settings = type("S", (), {"model": "fake-model"})()
        sent = 0

        def worst_case_cost(self, prompt_chars, max_tokens):
            return 1.0  # more than the whole default $0.25 cap

        async def complete(self, *a):
            Pricey.sent += 1
            raise AssertionError("must not be called")

    from frigil.agent.executor import tool_catalog_for_prompt
    from frigil.agent.planners import LLMPlanner

    sc = load_scenario("S01")
    ctx = runner.create_run(sc, sc.default_profile, "rules")
    ctx.planner = LLMPlanner(Pricey(), tool_catalog_for_prompt())
    result = asyncio.run(runner.run(ctx))
    assert Pricey.sent == 0
    assert "budget" in result["reason"]
    assert "model.budget_refused" in [e["kind"] for e in runner.audit.entries(ctx.run_id)]


# ------------------------------------------------------------------ 8. freshness without a watch window
def test_feed_that_goes_silent_while_other_events_arrive_is_stale(runner):
    sc = load_scenario("S02")
    readings = [e for e in sc.events if e.kind == "reading"]
    last = readings[-1].sim_time
    keep = readings[: len(readings) // 2]
    late = Event("N900", "note", last, {"source": "night log", "text": "Routine check, nothing to report."})
    sc.events = keep + [late]
    sc.watch_window = None
    ctx = runner.create_run(sc, sc.default_profile, "rules")
    result = asyncio.run(runner.run(ctx))
    ds = build_report(ctx, None, None, [])["detection"]["data_status"]
    assert ds["status"] == "stale" and ds["freshness_reference"]["basis"] == "last_event_received"
    assert result["final_state"] == "needs_human_review"


# ------------------------------------------------------------------ 9. context re-read when it changes
def test_controller_message_logged_after_the_first_read_is_picked_up(runner):
    sc = load_scenario("S01")
    last = max(e.sim_time for e in sc.events)
    sc.context["equipment"]["events"].append({"ts": last, "code": "INFO", "message": "Technician note: fan checked."})
    ctx = runner.create_run(sc, sc.default_profile, "rules")
    asyncio.run(runner.run(ctx))
    entries = runner.audit.entries(ctx.run_id)
    assert any(e["kind"] == "context.changed_since_read" and e["data"]["signal"] == "equipment" for e in entries)
    assert len(ctx.context_read["equipment"]["events"]) == len(sc.context["equipment"]["events"])


# ------------------------------------------------------------------ 10. diagnosis says how a cause is supported
def test_diagnosis_states_its_basis(runner):
    ctx, _ = run(runner, "S01")
    d = ctx.diagnosis
    assert d["basis"] in ("direct", "direct_plus_exclusion")
    assert d["direct_sources"][d["best"]]
    assert (d["confidence"] == "high") == (d["basis"] == "direct")


# ------------------------------------------------------------------ 11. a real logger export, mapped
def test_logger_csv_export_runs_end_to_end_without_inventing_anything(runner):
    sc = logger_csv_scenario(EXAMPLES / "logger-export.example.csv", EXAMPLES / "logger-mapping.example.json", "SYN-ALPHA")
    n_rows = len((EXAMPLES / "logger-export.example.csv").read_text(encoding="utf-8").strip().splitlines()) - 1
    assert len(sc.events) == n_rows and not sc.lots
    ctx = runner.create_run(sc, "SYN-ALPHA", "rules")
    result = asyncio.run(runner.run(ctx))
    assert runner.db.query_one("SELECT COUNT(*) n FROM readings WHERE run_id=?", (ctx.run_id,))["n"] == n_rows
    assert runner.db.query("SELECT 1 FROM incidents WHERE run_id=? AND kind='excursion'", (ctx.run_id,))
    assert result["final_state"] in ("pending_external_decision", "incident_open")
    body = runner.db.query_one("SELECT body FROM notices WHERE run_id=? AND template='excursion_alert'", (ctx.run_id,))["body"]
    assert "No lots are recorded" in body
    assert ":" not in [p.name for p in runner.settings.traces_dir.glob("*.jsonl")][-1].split("_", 1)[1]


def test_logger_export_in_local_time_needs_a_declared_offset(tmp_path):
    mapping = json.loads((EXAMPLES / "logger-mapping.example.json").read_text(encoding="utf-8"))
    del mapping["utc_offset"]
    m = tmp_path / "map.json"
    m.write_text(json.dumps(mapping), encoding="utf-8")
    with pytest.raises(ValueError, match="utc_offset"):
        logger_csv_scenario(EXAMPLES / "logger-export.example.csv", m, "SYN-ALPHA")


# ------------------------------------------------------------------ 12. local model, no key
def test_local_openai_compatible_server_needs_no_key_and_gets_no_auth_header():
    s = LLMSettings(provider="openai_compatible", model="local-model", base_url="http://127.0.0.1:11434/v1/", api_key="",
                    price_input_per_mtok=None, price_output_per_mtok=None)
    assert s.local and s.configured
    remote = dataclasses.replace(s, base_url="https://api.example.com/v1/")
    assert not remote.configured
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"actions": []}'}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

    client = LLMClient(s, 5)
    orig = httpx.AsyncClient
    httpx.AsyncClient = lambda **kw: orig(transport=httpx.MockTransport(handler), **kw)
    try:
        resp = asyncio.run(client.complete("sys", "user", 50))
    finally:
        httpx.AsyncClient = orig
    assert seen["auth"] is None and resp.cost_usd is None


# ------------------------------------------------------------------ 13. console token
def test_console_token_is_required_when_set(settings, monkeypatch):
    from frigil.api.app import create_app

    monkeypatch.setenv("FRIGIL_CONSOLE_TOKEN", "t-123")
    client = TestClient(create_app())
    assert client.get("/api/meta").status_code == 401
    assert client.get("/api/meta", headers={"x-frigil-token": "wrong"}).status_code == 401
    assert client.get("/api/meta", headers={"x-frigil-token": "t-123"}).status_code == 200
    assert client.get("/").status_code == 200  # the static page itself; it asks for the token


def test_remote_bind_without_token_refuses_to_start(settings, monkeypatch):
    from frigil.api.app import create_app

    monkeypatch.setenv("FRIGIL_HOST", "0.0.0.0")
    monkeypatch.setenv("FRIGIL_CONSOLE_TOKEN", "")
    with pytest.raises(RuntimeError, match="FRIGIL_CONSOLE_TOKEN"):
        create_app()
