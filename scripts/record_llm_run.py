"""Append a REAL hosted-model run to tests/model-selection/REAL_RUNS.md, from its trace file.

  python scripts/record_llm_run.py traces/llm/<run_id>_<scenario>.jsonl

Every value comes from the trace's run record (written by Frigil from provider-reported usage).
Runs whose planner is not `llm` are refused, so rules or oracle runs cannot be recorded as LLM runs.
The trace is also checked for API-key-like strings before anything is recorded.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "tests" / "model-selection" / "REAL_RUNS.md"
sys.path.insert(0, str(ROOT / "src"))
from frigil.security import looks_like_api_key  # noqa: E402  (same key formats as the runtime redactor)


def main(path: str) -> int:
    trace = Path(path)
    text = trace.read_text(encoding="utf-8")
    if looks_like_api_key(text):
        print("Refused: the trace contains an API-key-like string. Do not commit it; report the issue.")
        return 2
    run = json.loads(text.splitlines()[0])
    if run.get("record") != "run" or run.get("planner") != "llm" or not run.get("model_calls"):
        print(f"Refused: planner={run.get('planner')!r}, model_calls={run.get('model_calls')!r}. Only real llm runs are recorded.")
        return 1
    calls = [json.loads(l) for l in text.splitlines()[1:] if '"model.response"' in l]
    rel = trace.resolve().relative_to(ROOT).as_posix()
    row = (f"| {run['started_at'][:16]}Z | {run['scenario_id']} | {run['model']} | {run['final_state']} | "
           f"{run['model_calls']} | {run['input_tokens']:,} | {run['output_tokens']:,} | ${run['cost_usd']:.4f} | "
           f"{len(calls)} | [{trace.name}](../../{rel}) |")
    content = TABLE.read_text(encoding="utf-8")
    if trace.name in content:
        print("Already recorded.")
        return 0
    content = content.replace("| _no real runs recorded yet_ | | | | | | | | | |\n", "")
    TABLE.write_text(content.rstrip("\n") + "\n" + row + "\n", encoding="utf-8")
    print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
