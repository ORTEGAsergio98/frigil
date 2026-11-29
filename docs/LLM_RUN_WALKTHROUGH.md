# One real LLM run, step by step

This page walks through one real run of Frigil's AI agent, so you can see what the model decided without
reading the raw trace. Every line below comes from
[`traces/llm/run-20261128T140914-02dd6a_S01.jsonl`](../traces/llm/run-20261128T140914-02dd6a_S01.jsonl),
the S01 run of the final pass with the delivered code. To watch it in the console with no key, run
`frigil serve`, choose **Replay saved trace** (this run is already selected) and press **Load replay**.

| | |
| --- | --- |
| Scenario | S01: a compressor fault warms fridge FR-01 above the synthetic range for about 45 minutes, then it recovers |
| Planner | `llm`, OpenAI `gpt-6-luna`, reasoning effort `low` |
| Policy profile | SYN-ALPHA (synthetic): range 2.5-7.5 °C, incident after 20 min out of range, 45 min cumulative budget |
| Human input during the run | none |
| Result | `pending_external_decision`: lots held, people notified, the decision on the stock left to a person |
| Model calls / tokens / cost | 15 calls, 56,832 input and 2,346 output tokens, **$0.0069** (Frigil's estimate from provider-reported usage) |
| Duration | 39 s with `--fast` (22 synthetic readings, 22:00 to 23:45 simulated time) |

## Who does what

- The **monitor** (deterministic code) re-evaluates the readings each time one arrives (22 times) and hands the
  model an observation: the readings, the verdict so far, what has been done and what was refused.
- The **model** decides what to do next: which signals to check, when to open or update the incident, which
  lots to hold, who to notify, whether to request a transfer, and what to write in the report. In this run it
  made 16 proposals.
- The **executor** checks every proposal against the schema, the policy, the current state, the limits and the
  kill switch, applies it in the sandbox, and verifies the result. It refused 1 of the 16 (a transfer asked
  for too early), and 1 read returned *unavailable* because that signal does not exist in this scenario; the
  console shows them as *Refused* and *Missing*.

## The night, as the model ran it

| Simulated time | The model proposed | Why (the model's own words) | Executor |
| --- | --- | --- | --- |
| 22:00 | consulted on the first reading; proposed nothing | readings in range | - |
| 22:30 | read door, power and equipment signals | "Check door context before deciding the incident." | allowed |
| 22:30 | read the neighbour unit signal | "Read available neighbor context." | **unavailable**: the signal does not exist in this scenario; recorded as unknown, never as "no problem" |
| 22:30 | read history and the backup fridge | "Check backup eligibility during the ongoing episode." | allowed |
| 22:30 | open an incident: cause refrigeration failure, medium confidence, evidence EV-01 to EV-03 | "Record the transient excursion and its supported diagnosis." | allowed, status *observation* |
| 22:30 | request a transfer of the three lots to backup fridge FR-02 | "Ongoing episode; backup eligibility is confirmed." | **refused**: too early; the profile only allows a transfer once the excursion is an incident (20 min out of range) |
| 22:50 | update the incident | "Record the deterministic incident verdict and supported diagnosis." | allowed, status *incident open* |
| 22:50 | open one P1 ticket | "Open the required excursion ticket." | allowed |
| 22:50 | page the night-duty role | "Send the required excursion alert." | allowed (sandbox pager) |
| 22:50 | request the transfer again | "Request a human transfer task because the ongoing episode's backup is confirmed eligible." | allowed: a task for a person, nothing moved |
| 23:15 | quarantine lots LOT-A1, LOT-A2, LOT-B1 | "The deterministic verdict requires quarantine, and these lots are available in the affected unit." | allowed: the 45 min budget is used up |
| 23:35 | mark the incident as waiting for a person's decision, send a recovery update | "The verdict reports recovery and the excursion incident is open." | allowed |
| 23:45 | write the handover report with its own summary | "morning handover report" | allowed; the summary was checked against the recorded facts and accepted |

The model's summary in the report:

> FR-01 had a recovered excursion totaling 45.0 minutes, with a peak of 11.2°C; diagnosis supported
> refrigeration failure with medium confidence. Lots LOT-A1, LOT-A2, and LOT-B1 are quarantined, and incident
> INC-02dd6a-EXC is pending external decision; the excursion ticket and alert and recovery update were recorded
> as delivered. A transfer task to FR-02 is awaiting human execution.

## What this run shows

- **Autonomy**: from the first reading to the report, no person approved anything. The model chose the order
  of its checks and actions; the executor only said yes or no.
- **Bounded autonomy**: the model's early transfer request was a reasonable instinct, but the policy did not
  allow it yet. The executor refused it, the refusal went back to the model, and the model asked again at
  the right moment. A missing signal was treated as unknown, not as good news.
- **Same outcome as the deterministic baseline**: the rules planner reaches the same final state with the
  same writes in this scenario, which is how the LLM runs are checked.
- **The decision on the stock stays with a person**: the lots are held, a transfer is requested and people are
  notified; nothing is released or discarded, because no tool for that exists.

The same night was run three more times on 2026-11-29: each run made the same 9 writes at the same times,
and none proposed the early transfer this time (section 5 of the runs table below).

Every other real LLM run, with its cost and outcome, is listed in
[tests/model-selection/REAL_RUNS.md](../tests/model-selection/REAL_RUNS.md).
