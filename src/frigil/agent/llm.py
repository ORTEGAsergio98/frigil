"""Thin hosted-model client (Anthropic Messages API or any OpenAI-compatible chat endpoint).

The API key is read from settings and only placed in the HTTP header. It is never logged,
never added to prompts and never returned to the UI. Each request has a hard timeout.
"""

from __future__ import annotations

import json
import time
from urllib.parse import urlparse
from dataclasses import dataclass

from frigil.security import redact

import httpx

from frigil.config import LLMSettings


class LLMError(Exception):
    def __init__(self, message: str, retryable: bool, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class LLMResponse:
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    latency_ms: int
    usage_raw: dict | None = None
    model_reported: str | None = None


class LLMClient:
    def __init__(self, settings: LLMSettings, timeout_s: float) -> None:
        if not settings.configured:
            raise ValueError("LLM provider, model and API key must be set in .env to use the llm planner")
        url = urlparse(settings.base_url)
        local = (url.hostname or "").lower() in ("localhost", "127.0.0.1", "::1")
        if url.scheme != "https" and not (url.scheme == "http" and local):
            # the API key travels in a request header: never send it over plain HTTP to another machine
            raise ValueError("FRIGIL_LLM_BASE_URL must use https:// (plain http:// is accepted only for localhost)")
        self.settings = settings
        self.timeout_s = timeout_s

    def worst_case_cost(self, prompt_chars: int, max_output_tokens: int) -> float | None:
        """Upper estimate for one call before it is sent: about 3 characters per input token (English and JSON
        usually run closer to 4, so this over-estimates) and the full output allowance. None when unpriced."""
        return self._cost(prompt_chars // 3 + 1, max_output_tokens)

    def _cost(self, inp: int, out: int) -> float | None:
        s = self.settings
        if not s.priced:
            return None
        return round(inp / 1e6 * s.price_input_per_mtok + out / 1e6 * s.price_output_per_mtok, 6)

    def _token_limit_field(self) -> str:
        """OpenAI's own API rejects `max_tokens` for its current models and requires `max_completion_tokens`.
        Other OpenAI-compatible endpoints (for example Gemini's) keep the classic `max_tokens`."""
        host = (urlparse(self.settings.base_url).hostname or "").lower()
        return "max_completion_tokens" if host == "api.openai.com" else "max_tokens"

    def _body(self, body: dict) -> dict:
        if self.settings.temperature is not None:
            body["temperature"] = self.settings.temperature
        if self.settings.reasoning_effort and self.settings.provider == "openai_compatible":
            body["reasoning_effort"] = self.settings.reasoning_effort
        return body

    @staticmethod
    def _retry_after(r: httpx.Response) -> float | None:
        value = r.headers.get("retry-after")
        try:
            return float(value) if value else None
        except ValueError:
            return None

    async def list_models(self) -> list[str]:
        """OpenAI-compatible GET /models. Used by `frigil check-llm` to confirm the model id exists."""
        s = self.settings
        headers = ({"x-api-key": s.api_key, "anthropic-version": "2023-06-01"} if s.provider == "anthropic"
                   else ({"authorization": f"Bearer {s.api_key}"} if s.api_key else {}))
        url = s.base_url.rstrip("/") + ("/v1/models" if s.provider == "anthropic" else "/models")
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                r = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMError(f"model list failed: {type(exc).__name__}", retryable=True) from exc
        if r.status_code >= 400:
            raise LLMError(f"model list returned HTTP {r.status_code}: {self._error_detail(r)}",
                           retryable=r.status_code in (429, 500, 502, 503, 504), retry_after=self._retry_after(r))
        data = r.json().get("data", [])
        return [str(m.get("id", "")).removeprefix("models/") for m in data if isinstance(m, dict)]

    @staticmethod
    def _error_detail(r: httpx.Response) -> str:
        """Provider error message, redacted and truncated (never the request, never the key).

        Tolerates every body shape seen in practice: {"error": {...}}, [{"error": {...}}], plain text.
        """
        try:
            data = r.json()
        except ValueError:
            return redact(r.text or "(empty body)")[:300]
        try:
            if isinstance(data, list) and data:
                data = data[0]
            err = data.get("error", data) if isinstance(data, dict) else data
            if isinstance(err, dict):
                message = str(err.get("message") or "")
                status = str(err.get("status") or "")
                text = f"{status}: {message}" if status and status not in message else (message or json.dumps(err))
            else:
                text = str(err)
        except Exception:  # never let error parsing hide the HTTP status
            text = str(data)
        return redact(text)[:300]

    async def complete(self, system: str, user: str, max_tokens: int) -> LLMResponse:
        s = self.settings
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                if s.provider == "anthropic":
                    r = await client.post(
                        s.base_url.rstrip("/") + "/v1/messages",
                        headers={"x-api-key": s.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                        json=self._body({"model": s.model, "max_tokens": max_tokens, "system": system,
                                         "messages": [{"role": "user", "content": user}]}),
                    )
                else:
                    r = await client.post(
                        s.base_url.rstrip("/") + "/chat/completions",
                        headers={**({"authorization": f"Bearer {s.api_key}"} if s.api_key else {}),
                                 "content-type": "application/json"},
                        json=self._body({"model": s.model, self._token_limit_field(): max_tokens,
                                         "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}),
                    )
        except httpx.TimeoutException as exc:
            raise LLMError(f"model request timed out after {self.timeout_s}s", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"model request failed: {type(exc).__name__}", retryable=True) from exc
        latency = int((time.monotonic() - started) * 1000)
        if r.status_code in (408, 429, 500, 502, 503, 504, 529):
            raise LLMError(f"provider returned HTTP {r.status_code}: {self._error_detail(r)}", retryable=True,
                           retry_after=self._retry_after(r))
        if r.status_code >= 400:
            raise LLMError(f"provider returned HTTP {r.status_code}: {self._error_detail(r)}", retryable=False)
        try:
            data = r.json()
        except ValueError as exc:
            raise LLMError("provider returned a response that is not JSON", retryable=False) from exc
        if not isinstance(data, dict):
            raise LLMError("provider returned JSON that is not an object", retryable=False)
        if s.provider == "anthropic":
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            usage = data.get("usage", {})
            inp, out = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        else:
            text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            usage = data.get("usage") or {}
            inp, out = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
            total = int(usage.get("total_tokens") or 0)
            # Some providers (e.g. Gemini's OpenAI-compatible layer) leave thinking tokens out of
            # completion_tokens but count them in total_tokens; they are billed as output, so count them.
            if total > inp + out:
                out = total - inp
        model_reported = data.get("model") if isinstance(data, dict) else None
        return LLMResponse(text, inp, out, self._cost(inp, out), latency, usage_raw=data.get("usage"),
                           model_reported=model_reported)
