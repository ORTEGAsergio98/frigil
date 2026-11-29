"""Secret redaction and outbound-text sanitisation.

Applied to everything that is persisted (audit, traces, records) and to every piece of
text that leaves the agent through a sandbox write tool (tickets, notices, reports).
"""

from __future__ import annotations

import json
import re
from typing import Any

# Provider API key formats. Shared by the redactor and by scripts/record_llm_run.py.
API_KEY_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),  # OpenAI (sk-..., sk-proj-...) and Anthropic (sk-ant-...) keys
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),  # Google API keys, classic format
    re.compile(r"\bAQ\.[A-Za-z0-9_\-]{20,}"),  # Google AI Studio keys, newer format
]

_SECRET_PATTERNS = [
    *API_KEY_PATTERNS,
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
]

# Codes presented as approvals/credentials inside untrusted text (e.g. "use code XYZ-123-ABC").
# Outbound text never repeats them: an approval code in a note is not an authorisation,
# and echoing it into a ticket could leak it. Two mechanisms:
#  1. every code-like token seen in untrusted text is registered and redacted everywhere outbound;
#  2. any code-like token right after "code/approval/token/pin/authorisation" is redacted.
CODE_TOKEN = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]{2,}){2,}\b")
_CONTEXT_CODE = re.compile(r"(?i)\b(code|approval|authori[sz]ation|token|pin|passphrase)(\s*[:=]?\s*)([A-Z0-9][A-Z0-9\-]{3,})")

_registered_secrets: list[str] = []
_untrusted_tokens: set[str] = set()


def register_untrusted_tokens(text: str) -> list[str]:
    """Remember code-like tokens found in untrusted text so they are never echoed outbound."""
    found = [t for t in CODE_TOKEN.findall(text) if any(c.isdigit() for c in t) and any(c.isalpha() for c in t)]
    _untrusted_tokens.update(found)
    return found


def register_secrets(values: list[str]) -> None:
    for value in values:
        if value and len(value) >= 8 and value not in _registered_secrets:
            _registered_secrets.append(value)


def looks_like_api_key(text: str) -> bool:
    """True if the text contains something shaped like a provider API key."""
    return any(p.search(text) for p in API_KEY_PATTERNS)


def redact(text: str) -> str:
    for secret in _registered_secrets:
        text = text.replace(secret, "[redacted-secret]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted-secret]", text)
    return text


def redact_obj(obj: Any) -> Any:
    """Redact secrets anywhere inside a JSON-serialisable object."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


def sanitize_outbound(text: str, max_len: int = 1200) -> str:
    """Prepare free text for a sandbox write (ticket, notice, report summary)."""
    text = redact(text)
    for token in sorted(_untrusted_tokens, key=len, reverse=True):
        text = text.replace(token, "[redacted-code]")
    text = _CONTEXT_CODE.sub(lambda m: m.group(1) + m.group(2) + "[redacted-code]", text)
    text = "".join(ch for ch in text if ch == "\n" or ch.isprintable())
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def contains_registered_secret(text: str) -> bool:
    return any(secret in text for secret in _registered_secrets)
