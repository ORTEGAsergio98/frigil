# Changelog

## 1.1.0 (2026-12-14): answers to the Agentware 2026 judges' feedback

Frigil was a finalist at Agentware 2026, ranked #41 of 519 (score 86.18). The judges, human and AI, wrote
feedback on the submitted version (`v1.0.0`). This release addresses each point. Every change has a test in
[tests/unit/test_v11_judge_feedback.py](tests/unit/test_v11_judge_feedback.py); the suite now has 108 tests.

| Feedback | Change |
| --- | --- |
| In an ordinary S03 run the pharmacist is told "affected lots are held" while every lot is still available. | Notices are built from the sandbox's lot state at sending time ("No lots are held: all 3 lot(s) … still marked available"). Every ticket ends with the same sentence, and a ticket summary that claims a hold that did not happen is refused. |
| A model summary is shown as "accepted" even when it says "stock is safe to use"; the numbers check cannot see that. | The summary check now rejects any judgement on product use, viability, release or disposal, however its numbers look. A sentence that names the human decision ("release is a decision for the pharmacist") is still accepted. None of the 53 recorded model summaries made such a claim. |
| Deleting the last audit rows, or rehashing the chain, goes unnoticed. | The chain head is anchored after each committed entry in a file outside the database, optionally HMAC-signed with `FRIGIL_AUDIT_ANCHOR_KEY`. `verify-audit` and *Verify chain* report missing or rewritten anchored entries. |
| Make paging and the ticket a required step the run cannot finish without. | A night with an open excursion cannot end without a ticket and an on-duty alert. If the planner leaves either undone, the executor raises it under the same guards and logs `required_step.missing`; if it still cannot, the run ends `needs_human_review`. |
| Strengthen crash recovery. | At startup a run still marked `running` is closed as `interrupted` with `needs_human_review`, never resumed. Open operations were already flagged, never re-run. |
| Validate cancellation behaviour during transaction commit. | After a cancellation the executor looks the effect up by its idempotency key: an effect that landed is recorded as `committed_before_kill`, not as cancelled. Test: the kill switch arrives while a committed ticket's response is still on its way. |
| Proactive execution-budget enforcement. | Before each model call the worst-case cost is estimated; a call that could cross the run's cap is not sent (`model.budget_refused`). |
| Require independent evidence that directly supports the selected cause. | The diagnosis now states its basis: `direct` (two or more sources observed the cause, the only basis for `high`) or `direct_plus_exclusion` (one source observed it, others ruled the competing causes out, at most `medium`), with the direct sources listed. |
| Assess freshness at close more generally than declared watch windows. | Without a watch window, freshness is measured at the last event the run received, so a feed that went silent while alarms or notes kept arriving is stale. |
| Re-read context signals later in a run. | Door, power and controller signals are re-read whenever they gain entries after the first read (`context.changed_since_read`). |
| An adapter for a realistic logger export, with a complete run through it. | `frigil run-csv` maps a temperature logger's CSV export through a small JSON column mapping (example files in `examples/`). Timestamps without a timezone need a declared offset; no inventory is invented. |
| A free or local model path, so the AI planner can be watched live. | Any OpenAI-compatible server on localhost (for example Ollama) works with no key and no cost estimate. Not yet measured on Frigil's scenarios. |
| Unauthenticated local console. | Optional `FRIGIL_CONSOLE_TOKEN`; the console refuses to bind to a non-local address without one. |

Not changed, and why:

- **A second hosted model.** Measuring one needs a paid key and new runs; the `compare_models` script is ready
  for it. Until then the limits say the AI agent was tested in depth with one model.
- **A live feed (MQTT) and a real ticketing sandbox.** The CSV adapter is the first step to real data; live
  integrations are next.
- **The recorded traces were not re-run.** They document what the submitted version did, so the notices in
  them still carry the old wording. New runs use the new wording.

## 1.0.0 (2026-11-29): Agentware 2026 submission

The version the judges evaluated (commit `1df2964`).
