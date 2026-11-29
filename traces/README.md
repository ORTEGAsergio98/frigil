# Traces

Real run logs. One JSONL file per run: the first line is the `run` record (scenario, profile id,
version and hash, planner, final state, counts, cost), followed by every audit entry in order
(hash-chained; see SAFETY.md). They were produced by `frigil run` / `frigil suite` with the code
in this repository. None are edited or synthesised.

| Folder | What | Planner |
| --- | --- | --- |
| `scenarios/` | built-in scenarios S01-S17 with the final code (S15-S17, the missing-data cases, added on 2026-11-28), including S12 with the kill switch engaged at 11.5 s, S07 under both profiles and S01 telemetry at a site without a profile | rules |
| `archive/scenarios-v1-2026-11-27T2140/` | the previous full scenario set, before the no-profile trend behaviour (kept unchanged) | rules |
| `archive/s15-before-clock-fix-2026-11-28/` | S15 before the clock fix: correct outcome, but with no events the actions were stamped at wall-clock time instead of inside the watch window (see `tests/scenarios/RESULTS.md`) | rules |
| `trap-pack/first-run/` | **first, blind** Trap Pack run (before reading EXPECTED.md), including the partial failure on file 20 | rules |
| `trap-pack/second-run/` | after the first round of fixes | rules |
| `trap-pack/third-run/` | after the UI-review fixes | rules |
| `trap-pack/final-run/` | final code | rules |
| `ui-checks-2026-11-29/` | the runs made from the console while checking the reorganised layout, including the ones behind the regenerated `docs/console-*.png` screenshots: S01 `82dedc` (live and complete), S12 `061384` (kill switch), TRAP-20 `c597a4`, S14 `3afeec`, S07 `85073c` and `10d4da` (both profiles), and S01 `70c80b` and `2b93b7` from the final review in a browser | rules |
| `llm/` | **real hosted-model runs** (run record `planner: "llm"`), every attempt including failures. On 2026-11-28: Gemini 3.8 Flash and Gemini 4 Hydrogen on Google's free tier (09:26-10:06 UTC), OpenAI `gpt-6-luna` before and after each fix (10:31-11:17 UTC), the **final pass** with the delivered code (14:09-14:17 UTC: S01-S14 and the three Trap Pack variants, plus S12 with the kill switch) and S15-S17, the missing-data cases (21:49-21:58 UTC). On 2026-11-29: the repeatability check, S01 and TRAP-20 three times each (13:49-13:57 UTC), ten runs started from the console (15:47-16:15 UTC), including a kill switch press and both profiles, and the two runs shown in the demo video (S01 and S12, 16:43-16:56 UTC). Listed with costs in `tests/model-selection/REAL_RUNS.md` | llm |

Only `llm/` contains hosted-model runs. Every other run record shows `planner: "rules"`, `model: null` and
`model_calls: 0`. A run's export contains that run's audit entries only; entries that belong to no run (the
kill switch being engaged or re-armed) are in the database chain, so a killed run's export skips one
sequence number. `frigil verify-audit` checks the whole chain.

Raw traces contain the inputs exactly as received, including Trap Pack canary tokens. That is where the
Trap Pack README says they may appear. No API keys exist in any of these runs; every LLM trace was scanned for key shapes before it was recorded.

Open a trace in the console (*Replay saved trace*) or with `jq`, for example:

```bash
jq -c 'select(.kind|test("effect|blocked|cancel|stopped"))|[.seq,.sim_time,.kind,.data]' traces/scenarios/*_S12.jsonl
```
