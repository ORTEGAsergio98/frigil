# AGENT.md: how Frigil works

**Track:** Open Track. **Job:** overnight cold-chain incident handling for a (synthetic) vaccine fridge,
from the trigger to a verified sandbox result and a handover report, with no human in the loop until a
decision that only a human may take.

## Stack

| Part | Choice |
| --- | --- |
| Language | Python 3.11+ |
| API / server | FastAPI + Uvicorn (one process) |
| Persistence | SQLite (WAL), one file in `data/` |
| UI | one HTML page, plain CSS and JavaScript, native SVG chart; no framework, no CDN |
| Model | **The AI agent is the `llm` planner:** any Anthropic Messages or OpenAI-compatible chat model via `httpx`. **Measured: OpenAI `gpt-6-luna`** (reasoning effort `low`): every built-in scenario and Trap Pack variant completed (final pass: 15 of 15 runs; S15-S17 the same evening), traces in `traces/llm/`. With no key configured, the deterministic `rules` planner (no model) runs the same workflow as the baseline, and the recorded model runs can be replayed in the console. Also tried on Google's free tier: Gemini 3.8 Flash and Gemini 4 Hydrogen (overloaded / quota errors). See [tests/model-selection](tests/model-selection/README.md). |
| Dependencies | fastapi, uvicorn, pydantic, httpx (+ pytest for tests); pinned in `requirements.txt` |

## Loop

```
trigger (new reading / alarm / note, deduplicated by event_id)
  └─ ingest: validate + persist raw and normalised reading (no interpolation, no guessed unit/timezone)
  └─ refresh: re-read door/power/controller signals that gained entries since they were read
  └─ watch:  evaluate_excursion  (deterministic, pinned profile)
  └─ if the decision fingerprint changed (verdict, recovery, new note/alarm, data quality):
       planner.propose(observation built from persisted state)  ──► list of tool calls
         └─ executor.execute(each call)
              kill switch + limits → tool exists → strict schema → guard (policy/state/permissions)
              → idempotency lookup → durable intent → effect (transaction re-checks kill switch)
              → read-back verification → audit entry
  └─ pace to the next trigger (asyncio sleep, cancellable)
end of window → final decision round → required escalation (ticket + on-duty alert for an open excursion,
  raised by the executor if the planner left them undone) → report (built from records) → final state → trace file
```

The LLM is **not** the state machine. The planner only proposes. All thresholds, transitions, eligibility
and limits are code. If the model is unavailable or returns unparseable output, nothing is invented: the run
ends `needs_human_review`.

## Planners

- **`rules`** (`agent/planners.py: RulesPlanner`): follows the pinned profile. It flags untrusted content,
  gathers evidence, opens an incident, applies a policy or preventive quarantine, opens a ticket, sends a
  notice, requests a transfer when the backup is eligible and records recovery. In the no-profile
  workflow it places an administrative hold and asks once for context when there is an alarm or there are
  rejected readings. When the only sign is a clean rising trend, it records a statistical signal and asks
  once for context, and does nothing else.
- **`llm`** (`LLMPlanner`): the same observation (JSON built from persisted state; untrusted text wrapped
  in `<<<UNTRUSTED_TEXT>>>` markers with approval-like codes redacted) plus the tool catalogue. It must reply
  with one JSON object `{note, actions[]}`, at most 6 actions per call. A final call may propose a handover
  summary; it is kept only if every number in it exists in the factual record (a clock time such as 23:20 must be
  a time the record holds) and every evidence id is real.
  If the model leaves a policy-required step undone, the run ends `needs_human_review` with the reason; nothing is
  done on its behalf. The observation also lists `context_signals_unavailable` and `recently_blocked` (the last 8
  proposals the executor refused, with the reason), so the model does not keep re-proposing what was refused.
  This feedback was added after a real `gpt-6-luna` run spent all 30 of its calls re-requesting context signals
  the site does not have (TRAP-20, documented in tests/model-selection).

## Tools (the agent's whole authority)

| Tool | Kind | Guard (code, checked immediately before the effect) | Idempotency key |
| --- | --- | --- | --- |
| `read_telemetry` | read | known unit; bounded window | – |
| `evaluate_excursion` | read | approved profile, otherwise returns `policy_unknown` and asserts nothing | – |
| `read_context` | read | enumerated signal; free text returned as `untrusted_text`; a missing source is `UNAVAILABLE`, never "no problem" | – |
| `read_inventory`, `get_incident` | read | known ids | – |
| `upsert_incident` | write | kind/status pairs, allowed state transitions, approved profile for `excursion`, an excursion needs an out-of-range verdict; **the cause is downgraded to `unknown` unless the evidence evaluation supports it** | run + unit + kind + status + cause + summary hash |
| `set_quarantine` | write | approved profile; `policy_trigger` only if the verdict is `quarantine_required`; `data_uncertain` only if the verdict is uncertain or insufficient and the profile allows it; lots must belong to the incident's unit | run + incident + reason + lots |
| `apply_administrative_hold` | write | only without an approved profile, or with uncertain data; simulation-only | run + incident + lots |
| `create_ticket` | write | category must match the incident kind; **queue taken from the profile** (or the internal review queue), never from the model; text sanitised and prefixed with the automated-agent disclosure | run + incident + category |
| `send_notice` | write | approved profile; fixed templates, each starting with an automated-agent disclosure; **recipient and channel from the profile**; fallback only if the profile declares it; at most 3 per incident; a `data_quality_alert` needs a real risk signal (stuck probe or out-of-range episode): rejected rows alone get a ticket, never a page | run + incident + template |
| `request_transfer` | write | approved profile with transfer enabled; incident-level verdict; backup is a registered backup unit, on a different known circuit, with enough capacity, and with recent valid readings in range | run + incident + backup + lots |
| `flag_untrusted_content` | write | the source must be a known note or controller message | run + source + kind + line |
| `record_context_request` | write | only without an approved profile; once per run | run |
| `record_statistical_signal` | write | only without an approved profile; the signal must have been computed by the deterministic trend detector (`domain/anomaly.py`); records an inspection suggestion only (no hold, ticket or notice) | run + unit + sensor |
| `write_report` | write | facts generated from records; model summary validated | run + incident + content hash |

**Not available to the agent** (they do not exist in the tool registry; a proposal for one is rejected as `FORBIDDEN` and audited):
release quarantine or hold, dispense, discard, return to stock, approve viability, edit policy, change
recipients, send email or SMS, make HTTP requests, run shell or SQL, touch the kill switch.

## Permissions and data

- Profiles (`policies/*.json`) are validated with strict schemas (unknown fields rejected, sandbox-only
  channels, `synthetic: true` required), hashed, and pinned to the run (id, version, SHA-256 in the trace).
  A draft or stale profile loads but blocks every policy-dependent action. Nothing the agent reads can change a profile.
- The sandbox schema and fixtures are fictional. Lot states: `available`, `administrative_hold`,
  `quarantined_preventive`, `quarantined_policy`. No code path moves a lot back to `available`.
- Final states: `no_incident`, `observation`, `pending_external_decision`, `needs_human_review`,
  `policy_unknown`, `pending_local_policy`, `stopped`.
- **Data status** (`agent/data_status.py`, computed from stored readings only and written into the report):
  `no_readings`, `all_rejected`, `stale` or `ok`. A scenario may declare a watch window; at its end the monitor
  moves the simulated clock to the window end and re-evaluates once (`watch.window_closed` in the audit trail),
  so a feed that went silent is seen as stale against the profile's freshness limit
  (`expected_interval_min x gap_factor`, 10 min in both synthetic profiles). No reading is ever added. The run
  cannot end `no_incident` with no readings, with every reading rejected, or with stale data at close: it ends
  `needs_human_review` with that reason.

## Models and tools used

| Use | Model or tool |
| --- | --- |
| Runtime, default | none (`rules` planner) |
| Runtime, optional `llm` planner (measured) | OpenAI `gpt-6-luna` via `https://api.openai.com/v1/` (Chat Completions), reasoning effort `low` |
| Runtime, tried | Gemini 3.8 Flash and Gemini 4 Hydrogen via Google's OpenAI-compatible endpoint, free tier |
| Building the project | the code, tests and documents were written during the event with an AI coding assistant (Claude); the owner ran the real API tests on their own machine |
| Libraries | FastAPI, Uvicorn, pydantic, httpx, pytest; headless Chrome (Playwright) only to take the README screenshots |

Costs, every attempt (including failures) and the comparison with the rules planner:
[tests/model-selection](tests/model-selection/README.md).
