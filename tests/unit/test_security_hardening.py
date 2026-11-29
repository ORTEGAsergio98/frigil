"""Defence-in-depth checks: transport of the API key, malformed provider replies, id-shaped arguments and
the console's browser security headers. Mock transports only; nothing here calls a real provider."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from frigil.agent.llm import LLMClient, LLMError
from frigil.agent.tools import QuarantineArgs, ReportArgs
from frigil.api.app import create_app
from frigil.config import LLMSettings

KEY = "fake-key-for-unit-tests-0123456789"


def _settings(base_url: str) -> LLMSettings:
    return LLMSettings(provider="openai_compatible", model="m-1", base_url=base_url, api_key=KEY,
                       price_input_per_mtok=0.1, price_output_per_mtok=0.5)


@pytest.mark.parametrize("url", ["http://provider.example/v1", "ftp://provider.example", "provider.example/v1"])
def test_the_api_key_is_never_sent_over_plain_http_to_another_machine(url):
    with pytest.raises(ValueError, match="https"):
        LLMClient(_settings(url), 5)


@pytest.mark.parametrize("url", ["https://api.openai.com/v1", "http://localhost:11434/v1", "http://127.0.0.1:8080/v1"])
def test_https_and_local_models_are_accepted(url):
    LLMClient(_settings(url), 5)


@pytest.mark.parametrize("reply", [httpx.Response(200, text="<html>proxy error</html>"), httpx.Response(200, json=["not", "an", "object"])])
def test_a_reply_that_is_not_a_json_object_is_a_clean_model_error(monkeypatch, reply):
    real = httpx.AsyncClient

    class Patched(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, transport=httpx.MockTransport(lambda request: reply), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", Patched)
    with pytest.raises(LLMError) as err:
        asyncio.run(LLMClient(_settings("https://provider.example/v1"), 5).complete("s", "u", 10))
    assert not err.value.retryable


def test_ids_in_lists_must_look_like_ids():
    QuarantineArgs(incident_id="INC-1", lot_ids=["LOT-A1"], reason="policy_trigger")
    with pytest.raises(ValidationError):
        QuarantineArgs(incident_id="INC-1", lot_ids=["LOT-A1; DROP TABLE lots"], reason="policy_trigger")
    with pytest.raises(ValidationError):
        ReportArgs(evidence_ids=["<img src=x onerror=alert(1)>"])


def test_console_cannot_be_framed_and_loads_only_its_own_code(settings):
    r = TestClient(create_app()).get("/")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'self'" in csp and "unsafe" not in csp
