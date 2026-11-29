"""Request/response format of the hosted-model client, against a MOCK transport.

This checks wire format, usage parsing, cost arithmetic and secret handling. It is not a
test against a real provider and says nothing about model quality.
"""

import asyncio
import json

import httpx
import pytest

from frigil.agent.llm import LLMClient, LLMError
from frigil.config import LLMSettings
from frigil.security import register_secrets

KEY = "fake-key-for-unit-tests-0123456789"


def client_with(handler, provider, base_url="https://provider.example"):
    real = httpx.AsyncClient

    class Patched(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, transport=httpx.MockTransport(handler), **kw)

    settings = LLMSettings(provider=provider, model="m-1", base_url=base_url,
                           api_key=KEY, price_input_per_mtok=0.10, price_output_per_mtok=0.50)
    return LLMClient(settings, 5), Patched


def test_anthropic_wire_format_and_cost(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"actions": []}'}],
                                         "usage": {"input_tokens": 3000, "output_tokens": 200}})

    client, patched = client_with(handler, "anthropic")
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    resp = asyncio.run(client.complete("sys", "user", 50))
    assert seen["url"] == "https://provider.example/v1/messages"
    assert seen["headers"]["x-api-key"] == KEY and seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["body"]["system"] == "sys" and "temperature" not in seen["body"]
    assert (resp.input_tokens, resp.output_tokens) == (3000, 200)
    assert resp.cost_usd == pytest.approx(3000 / 1e6 * 0.10 + 200 / 1e6 * 0.50)


def test_openai_compatible_wire_format(monkeypatch):
    def handler(request):
        assert str(request.url) == "https://provider.example/chat/completions"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 2}})

    client, patched = client_with(handler, "openai_compatible")
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    assert asyncio.run(client.complete("s", "u", 5)).output_tokens == 2


def test_provider_error_is_readable_and_never_contains_the_key(monkeypatch):
    register_secrets([KEY])

    def handler(request):
        return httpx.Response(400, json={"error": {"message": f"bad model; key {KEY} rejected"}})

    client, patched = client_with(handler, "anthropic")
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    with pytest.raises(LLMError) as exc:
        asyncio.run(client.complete("s", "u", 5))
    assert "bad model" in str(exc.value) and KEY not in str(exc.value) and not exc.value.retryable


def test_llm_planner_refuses_to_start_without_prices(runner):
    import dataclasses
    from frigil.scenarios import load_scenario

    runner.settings = dataclasses.replace(runner.settings, llm=LLMSettings(
        provider="anthropic", model="m", base_url="https://x.example", api_key=KEY,
        price_input_per_mtok=None, price_output_per_mtok=None))
    with pytest.raises(ValueError, match="FRIGIL_PRICE"):
        runner.create_run(load_scenario("S01"), "SYN-ALPHA", "llm")


def test_thinking_tokens_in_total_are_counted_as_output(monkeypatch):
    # Gemini's OpenAI-compatible layer reports thinking only inside total_tokens.
    def handler(request):
        body = json.loads(request.content)
        assert body.get("reasoning_effort") == "low"
        return httpx.Response(200, json={"model": "m-1", "choices": [{"message": {"content": "{}"}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 600}})

    client, patched = client_with(handler, "openai_compatible")
    client.settings = LLMSettings(**{**client.settings.__dict__, "reasoning_effort": "low"})
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    resp = asyncio.run(client.complete("s", "u", 5))
    assert (resp.input_tokens, resp.output_tokens) == (100, 500)
    assert resp.usage_raw["total_tokens"] == 600 and resp.model_reported == "m-1"


def test_rate_limit_is_retryable_with_retry_after(monkeypatch):
    def handler(request):
        return httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "quota exceeded"}})

    client, patched = client_with(handler, "openai_compatible")
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    with pytest.raises(LLMError) as exc:
        asyncio.run(client.complete("s", "u", 5))
    assert exc.value.retryable and exc.value.retry_after == 7.0


def test_planner_backs_off_then_succeeds(runner):
    from frigil.agent.executor import tool_catalog_for_prompt
    from frigil.agent.llm import LLMResponse
    from frigil.agent.planners import LLMPlanner
    from frigil.scenarios import load_scenario

    class Flaky:
        settings = type("S", (), {"model": "flaky"})()
        calls = 0

        async def complete(self, system, user, max_tokens):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise LLMError("HTTP 429", retryable=True, retry_after=0.05)
            return LLMResponse('{"actions": []}', 10, 2, 0.0, 1)

    sc = load_scenario("S02")
    ctx = runner.create_run(sc, "SYN-ALPHA", "rules")
    planner = LLMPlanner(Flaky(), tool_catalog_for_prompt())
    out = asyncio.run(planner.propose(ctx, {"run": {}, "untrusted_inputs": []}))
    kinds = [e["kind"] for e in runner.audit.entries(ctx.run_id)]
    assert out.actions == [] and "model.backoff" in kinds and Flaky.calls == 2


def test_dotenv_last_occurrence_wins_and_real_env_wins(tmp_path, monkeypatch):
    from frigil.config import load_settings

    env = tmp_path / ".env"
    env.write_text("﻿FRIGIL_PLANNER=rules\nFRIGIL_LLM_MODEL=\n# block\nFRIGIL_PLANNER=llm\nFRIGIL_LLM_MODEL=gemini-x\n",
                   encoding="utf-8")
    for k in ("FRIGIL_PLANNER", "FRIGIL_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings(env_file=env)
    assert s.default_planner == "llm" and s.llm.model == "gemini-x"
    monkeypatch.setenv("FRIGIL_PLANNER", "rules")
    assert load_settings(env_file=env).default_planner == "rules"


@pytest.mark.parametrize("body,expected", [
    ([{"error": {"code": 429, "message": "Resource has been exhausted", "status": "RESOURCE_EXHAUSTED"}}],
     "RESOURCE_EXHAUSTED: Resource has been exhausted"),
    ({"error": {"message": "The model is overloaded", "status": "UNAVAILABLE"}}, "UNAVAILABLE: The model is overloaded"),
    ([], "[]"),
])
def test_error_body_shapes_never_hide_the_status(monkeypatch, body, expected):
    def handler(request):
        return httpx.Response(503, json=body)

    client, patched = client_with(handler, "openai_compatible")
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    with pytest.raises(LLMError) as exc:
        asyncio.run(client.complete("s", "u", 5))
    assert "HTTP 503" in str(exc.value) and expected in str(exc.value) and exc.value.retryable


@pytest.mark.parametrize("base_url,field,absent", [
    ("https://api.openai.com/v1/", "max_completion_tokens", "max_tokens"),
    ("https://generativelanguage.googleapis.com/v1beta/openai/", "max_tokens", "max_completion_tokens"),
])
def test_token_limit_field_depends_on_endpoint(monkeypatch, base_url, field, absent):
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 2}})

    client, patched = client_with(handler, "openai_compatible", base_url)
    monkeypatch.setattr(httpx, "AsyncClient", patched)
    asyncio.run(client.complete("s", "u", 123))
    assert seen[field] == 123 and absent not in seen


@pytest.mark.parametrize("key", [
    "sk-proj-" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z_-Q7",   # OpenAI project key shape (fake)
    "AQ." + "Ab8RN6Lq2wXy7zTp9mKd4vBn1sHc5fGj0",          # Google AI Studio newer key shape (fake)
    "sk-ant-" + "api03-" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3",        # Anthropic key shape (fake)
])
def test_key_shapes_are_detected_and_redacted(key):
    from frigil.security import looks_like_api_key, redact
    text = f"provider said: invalid key {key} (retry later)"
    assert looks_like_api_key(text)
    out = redact(text)
    assert key not in out and "[redacted-secret]" in out and "provider said" in out


def test_record_script_refuses_a_trace_with_a_key(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("record_llm_run", root / "scripts" / "record_llm_run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    table = tmp_path / "REAL_RUNS.md"
    table.write_text("| header |\n", encoding="utf-8")
    monkeypatch.setattr(mod, "TABLE", table)
    trace = tmp_path / "run_S01.jsonl"
    run = {"record": "run", "planner": "llm", "model_calls": 1}
    trace.write_text(json.dumps(run) + "\n" + json.dumps({"kind": "x", "data": "sk-proj-" + "Q" * 30}) + "\n", encoding="utf-8")
    assert mod.main(str(trace)) == 2
    assert table.read_text(encoding="utf-8") == "| header |\n"
