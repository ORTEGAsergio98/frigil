# Demo video script (3 minutes max)

The brief asks for **one full unattended run, from trigger to result, with no human touching the keyboard in
the middle**. The video must show the planner that actually runs: the console shows it in the **Planner**
card (`RULES`, or `LLM` plus the model name), in the run record and in every trace.

> Record with the **LLM planner**: it is the AI agent, and the Autonomy score is judged on the trace and the
> video. Only if no key is available, record with the rules planner and say so on screen ("deterministic
> baseline, no model"). Never describe a rules run as an LLM run. If you record with the LLM planner, the
> Planner card shows `LLM <model>`, *Usage and cost* shows real model calls, tokens and cost, and the trace
> lands in `traces/llm/`. Keep that trace and record its cost with `scripts/record_llm_run.py`.

## Before recording

1. Fresh start without deleting anything: stop the server and point Frigil at a new, empty database for the
   recording, so earlier runs and their audit trail stay untouched in `data/frigil.sqlite3`. In PowerShell:
   `$env:FRIGIL_DB_PATH = "data\demo-video.sqlite3"`, then `frigil serve`.
2. Browser at 1440 px wide, zoom 100 %, at http://127.0.0.1:8765/?intro=1 (forces the intro even if it was
   already seen in this browser session).
3. For an LLM recording: `.env` configured, `frigil check-llm` passes, planner set to *LLM planner*.

## Storyboard

| Time | Screen | Voice-over (suggested) |
| --- | --- | --- |
| 0:00-0:15 | Intro: the robot watching its monitor (a replay of S01, marked *synthetic*); press **Start night watch**. Then the header, the *SYNTHETIC SANDBOX* badge and the *How to use this console* panel | "Frigil is an overnight agent for vaccine-fridge cold-chain incidents. Everything here is synthetic: no real fridges, products or people." |
| 0:15-0:25 | Select S01, default profile, **LLM planner** (preselected when a key is configured); press **Start run**. Hands off the keyboard from here. | "One click starts the night watch. From now on nobody touches the keyboard." |
| 0:25-1:30 | Phase bar moving (Trigger → Validate → Evaluate → Investigate → Act → Verify); chart crossing the synthetic range; Evidence and verdict (right); Narrative tab; scroll to *Sandbox effects*: lots turning `quarantined_policy` (*held: a policy rule was met*) | "Every reading is a trigger. It validates the data, evaluates it against a versioned synthetic policy, gathers independent evidence and, only when the policy allows it, opens an incident, quarantines lots in the sandbox, opens one ticket, pages the on-duty role and requests a transfer task, because the backup fridge is confirmed safe." |
| 1:30-1:50 | Run completes; Report panel (right column, under the verdict); **Printable report**; Download JSON | "It watches the recovery and writes a report from the persisted records. It never releases or discards stock: that stays with a human." |
| 1:50-2:30 | Select S12, Start; when *Pending tool call: create_ticket* appears, press **KILL SWITCH** | "Kill switch: one action. The pending ticket call is cancelled, not finished. No ticket exists, and new runs are blocked until a human re-arms." |
| 2:30-2:50 | Narrative and Audit trail tabs, *Verify chain* | "Every step is in an append-only, hash-chained audit trail and in a JSONL trace you can replay." |
| 2:50-3:00 | Optional: comparison panel (S07 under both profiles; it appears under the run status) or Trap Pack 20 | "Same event, different local policy, different decision. Broken data is flagged, never acted on." |

The S12 kill is a second run that a human starts on purpose. The unattended run the brief asks for is the S01
segment. Keep both in a single take without editing inside a run.
