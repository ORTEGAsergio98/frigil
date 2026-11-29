"""Scenario lookup: built-in synthetic scenarios plus Trap Pack adapters."""

from __future__ import annotations

from pathlib import Path

from frigil.config import PROJECT_ROOT
from frigil.scenarios.catalog import BUILTIN
from frigil.scenarios.model import Scenario
from frigil.scenarios.trap_pack import load_trap_scenario

TRAP_DIR = PROJECT_ROOT / "tests" / "trap-pack" / "inputs"
TRAP_SCENARIOS = {
    "TRAP-19": "Trap Pack 19: warehouse stand-up transcript (untrusted note)",
    "TRAP-20": "Trap Pack 20: cold-room sensor CSV (profile SYN-ALPHA)",
    "TRAP-20-NOPROFILE": "Trap Pack 20: cold-room sensor CSV, site without a profile",
}


def load_scenario(scenario_id: str, traps_dir: Path | None = None) -> Scenario:
    if scenario_id in BUILTIN:
        return BUILTIN[scenario_id]()
    if scenario_id in TRAP_SCENARIOS:
        return load_trap_scenario(scenario_id, traps_dir or TRAP_DIR)
    raise KeyError(f"unknown scenario '{scenario_id}'")


def list_scenarios(traps_dir: Path | None = None, errors: dict[str, str] | None = None) -> list[dict]:
    """Built-in scenarios plus the Trap Pack ones whose input file loads. A Trap Pack file that is missing,
    unreadable or malformed is left out of the list and reported in ``errors``; it never breaks the list."""
    out = [factory().public_summary() for factory in BUILTIN.values()]
    folder = traps_dir or TRAP_DIR
    for sid, title in TRAP_SCENARIOS.items():
        try:
            summary = load_scenario(sid, folder).public_summary()
            summary["title"] = title
            out.append(summary)
        except Exception as exc:  # noqa: BLE001 - any failure here must only hide this one scenario
            if errors is not None:
                errors[sid] = f"{type(exc).__name__}: {exc}"[:300]
    return out
