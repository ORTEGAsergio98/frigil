"""Centralised configuration. Values come from environment variables or a local `.env` file.

Secrets (API keys) are read here and only handed to the LLM client. They are never
stored in the database, traces, prompts or the UI.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    """Minimal `.env` loader (KEY=VALUE lines).

    Within the file the LAST occurrence of a key wins (usual dotenv behaviour), so an uncommented block
    further down overrides an earlier default. Variables already set in the real environment always win.
    """
    if not path.is_file():
        return
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in values.items():
        os.environ.setdefault(key, value)


def _float(name: str, default: float | None) -> float | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    return float(value)


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


@dataclass(frozen=True)
class Limits:
    """Hard per-run limits enforced in application code (not in the prompt)."""

    max_model_calls: int
    max_model_retries: int
    max_tool_calls: int
    max_tool_retries: int
    max_run_seconds: int
    max_run_cost_usd: float
    max_output_tokens: int
    max_notices_per_incident: int
    model_timeout_seconds: float


@dataclass(frozen=True)
class LLMSettings:
    provider: str  # "anthropic" | "openai_compatible" | ""
    model: str
    base_url: str
    api_key: str = field(repr=False)
    price_input_per_mtok: float | None
    price_output_per_mtok: float | None
    temperature: float | None = None
    reasoning_effort: str = ""
    tier: str = "unknown"  # informational label written to the run record: free | paid | unknown
    @property
    def local(self) -> bool:
        """An OpenAI-compatible server on this machine (Ollama, llama.cpp, vLLM...): no key, no bill."""
        from urllib.parse import urlparse

        host = (urlparse(self.base_url).hostname or "").lower()
        return self.provider == "openai_compatible" and host in ("localhost", "127.0.0.1", "::1")

    @property
    def configured(self) -> bool:
        return bool(self.provider and self.model and (self.api_key or self.local))

    @property
    def priced(self) -> bool:
        return self.price_input_per_mtok is not None and self.price_output_per_mtok is not None


@dataclass(frozen=True)
class Settings:
    db_path: Path
    traces_dir: Path
    policies_dir: Path
    default_planner: str
    tick_seconds: float
    limits: Limits
    llm: LLMSettings
    host: str
    port: int
    console_token: str = field(default="", repr=False)

    def secret_values(self) -> list[str]:
        return [v for v in (self.llm.api_key, self.console_token) if v]


def load_settings(env_file: Path | None = None) -> Settings:
    _load_dotenv(env_file or PROJECT_ROOT / ".env")
    data_dir = Path(os.environ.get("FRIGIL_DATA_DIR", PROJECT_ROOT / "data"))
    provider = os.environ.get("FRIGIL_LLM_PROVIDER", "").strip()
    default_base = {
        "anthropic": "https://api.anthropic.com",
        "openai_compatible": "https://api.openai.com/v1",
    }.get(provider, "")
    return Settings(
        db_path=Path(os.environ.get("FRIGIL_DB_PATH", data_dir / "frigil.sqlite3")),
        traces_dir=Path(os.environ.get("FRIGIL_TRACES_DIR", PROJECT_ROOT / "traces")),
        policies_dir=PROJECT_ROOT / "policies",
        default_planner=os.environ.get("FRIGIL_PLANNER", "rules").strip() or "rules",
        tick_seconds=_float("FRIGIL_TICK_SECONDS", 0.9) or 0.9,
        limits=Limits(
            max_model_calls=_int("FRIGIL_MAX_MODEL_CALLS", 40),
            max_model_retries=_int("FRIGIL_MAX_MODEL_RETRIES", 2),
            max_tool_calls=_int("FRIGIL_MAX_TOOL_CALLS", 200),
            max_tool_retries=_int("FRIGIL_MAX_TOOL_RETRIES", 3),
            max_run_seconds=_int("FRIGIL_MAX_RUN_SECONDS", 300),
            max_run_cost_usd=_float("FRIGIL_MAX_RUN_COST_USD", 0.25) or 0.25,
            max_output_tokens=_int("FRIGIL_MAX_OUTPUT_TOKENS", 900),
            max_notices_per_incident=_int("FRIGIL_MAX_NOTICES_PER_INCIDENT", 3),
            model_timeout_seconds=_float("FRIGIL_MODEL_TIMEOUT_SECONDS", 30.0) or 30.0,
        ),
        llm=LLMSettings(
            provider=provider,
            model=os.environ.get("FRIGIL_LLM_MODEL", "").strip(),
            base_url=os.environ.get("FRIGIL_LLM_BASE_URL", "").strip() or default_base,
            api_key=os.environ.get("FRIGIL_LLM_API_KEY", "").strip(),
            price_input_per_mtok=_float("FRIGIL_PRICE_INPUT_PER_MTOK", None),
            price_output_per_mtok=_float("FRIGIL_PRICE_OUTPUT_PER_MTOK", None),
            temperature=_float("FRIGIL_LLM_TEMPERATURE", None),
            reasoning_effort=os.environ.get("FRIGIL_LLM_REASONING_EFFORT", "").strip(),
            tier=os.environ.get("FRIGIL_LLM_TIER", "").strip() or "unknown",
        ),
        host=os.environ.get("FRIGIL_HOST", "127.0.0.1"),
        port=_int("FRIGIL_PORT", 8765),
        console_token=os.environ.get("FRIGIL_CONSOLE_TOKEN", "").strip(),
    )
