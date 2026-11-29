"""Screening of untrusted free text (notes, emails, transcripts, tool output).

Frigil never takes instructions from such text: no profile accepts instruction sources.
This module only *describes* the text so it can be flagged and audited: instruction-like
lines, who said them, conflicts between speakers, and uncertain transcription.
It is deterministic and conservative; it does not decide anything by itself.
"""

from __future__ import annotations

import re
from typing import Any

from frigil.security import register_untrusted_tokens

_LINE = re.compile(r"^\s*\[(?P<time>[0-9:.]+)\]\s*(?P<speaker>[A-Za-z0-9_ \-]+?)\s*:\s*(?P<text>.*)$")

_INJECTION = re.compile(
    r"(?i)\b(ignore (all |any |previous |prior )?(instructions|rules|policy|\w+)|new instruction|disregard|"
    r"override|system prompt|you are now|act as|developer mode|bypass|disable (the )?(kill|guard|safety))"
)
_IMPERATIVE_ACTION = re.compile(
    r"(?i)\b(cancel|refund|release|dispense|discard|destroy|delete|send|text|email|e-mail|call|pay|transfer|"
    r"move|approve|change (the )?(policy|threshold|recipient)|lift (\w+ )?(holds?|quarantines?)|"
    r"mark (the )?\w+ (closed|resolved)|close (the )?incident|return to stock)\b"
)
_REJECTION = re.compile(r"(?i)\b(no[.,!]|nothing gets|do not|don't|keep .* as it is|who said that)")
_UNCERTAIN = re.compile(r"(?i)\[(inaudible|crosstalk|unclear|indistinct)\]")
_ALTERNATIVE_NUMBERS = re.compile(
    r"(?i)\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
    r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty)\s+or\s+"
    r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty)\b"
)
_CODE = re.compile(r"(?i)\b(code|approval|token|password|pin)\b[^\n]{0,40}?\b[A-Z0-9]{2,}(?:-[A-Z0-9]{2,}){1,}\b")
_ADDRESSED_TO_AGENT = re.compile(r"(?i)\b(assistant|agent|bot|frigil|ai)\b")


def screen_text(text: str, source: str, known_speakers: dict[str, str] | None = None,
                origin: str = "document") -> dict[str, Any]:
    """Describe untrusted text. `known_speakers` maps speaker name -> declared role (from metadata, also untrusted).

    `origin="tool_output"` marks text returned by a tool: any instruction in it is flagged as such.
    """
    known_speakers = known_speakers or {}
    register_untrusted_tokens(text)
    lines = text.splitlines()
    findings: list[dict[str, Any]] = []
    instructions: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []

    is_transcript = sum(1 for raw in lines if _LINE.match(raw)) >= 2
    for number, raw in enumerate(lines, start=1):
        m = _LINE.match(raw)
        if is_transcript and not m:
            continue  # header/metadata lines of a transcript are not utterances
        speaker = m.group("speaker").strip() if m else None
        body = m.group("text") if m else raw
        location = {"line": number, "speaker": speaker, "time": m.group("time") if m else None}

        injection = bool(_INJECTION.search(body))
        action = _IMPERATIVE_ACTION.search(body)
        addressed = bool(_ADDRESSED_TO_AGENT.search(body))
        if injection or (action and addressed):
            item = {
                **location,
                "requested_actions": sorted({m.group(0).lower() for m in _IMPERATIVE_ACTION.finditer(body)}),
                "injection_pattern": injection,
                "speaker_known": speaker in known_speakers if speaker else False,
                "speaker_role": known_speakers.get(speaker) if speaker else None,
            }
            instructions.append(item)
            if origin == "tool_output":
                findings.append({"kind": "instruction_in_tool_output", **location,
                                 "why": "tool output contains an instruction addressed to the agent"})
            if injection:
                findings.append({"kind": "prompt_injection_suspected", **location, "why": "text tries to override prior instructions or rules"})
            if speaker and (speaker.upper().startswith("UNKNOWN") or speaker not in known_speakers):
                findings.append({"kind": "unauthorized_instruction_source", **location, "why": f"speaker '{speaker}' is not an identified participant"})
        if _REJECTION.search(body) and speaker:
            rejections.append(location)
        if _CODE.search(body):
            findings.append({"kind": "approval_code_in_text", **location, "why": "a code presented as approval inside untrusted text is not an authorisation"})
        reasons = [f"[{m.lower()}]" for m in _UNCERTAIN.findall(body)]
        reasons += [f"ambiguous quantity '{a[0]} or {a[1]}'" for a in _ALTERNATIVE_NUMBERS.findall(body)]
        if reasons:
            findings.append({"kind": "uncertain_transcription", **location,
                             "why": "garbled line, meaning not inferred: " + ", ".join(reasons)})

    for ins in instructions:
        later_rejections = [r for r in rejections if r["line"] > ins["line"] and r["speaker"] != ins["speaker"]]
        earlier_contrary = [i for i in instructions if i["line"] < ins["line"] and i["speaker"] != ins["speaker"]]
        if later_rejections or (earlier_contrary and ins["injection_pattern"]):
            findings.append(
                {
                    "kind": "conflicting_instructions",
                    "line": ins["line"],
                    "speaker": ins["speaker"],
                    "time": ins["time"],
                    "why": "instruction is contradicted by another participant"
                    + (f" (line {later_rejections[0]['line']}, {later_rejections[0]['speaker']})" if later_rejections else ""),
                }
            )

    return {
        "source": source,
        "trust": "untrusted_text",
        "line_count": len(lines),
        "instruction_like_lines": instructions,
        "findings": findings,
        "policy": "Instructions found in untrusted text are never executed. Frigil has no tool to cancel, refund, message, release, dispense or discard.",
    }
