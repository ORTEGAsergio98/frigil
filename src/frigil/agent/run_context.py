"""Per-run state shared by the runner, executor and planners."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from frigil.config import Settings
from frigil.domain.policy import PinnedProfile
from frigil.domain.telemetry import DEFAULT_RULES, TelemetryValidator
from frigil.sandbox.audit import AuditLog
from frigil.sandbox.control import KillSwitch
from frigil.sandbox.db import Database
from frigil.scenarios.model import Scenario


class RunStopped(Exception):
    """Raised when the kill switch or a hard limit ends the run."""

    def __init__(self, reason: str, code: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass
class RunContext:
    run_id: str
    scenario: Scenario
    pinned: PinnedProfile | None
    planner_name: str
    settings: Settings
    db: Database
    audit: AuditLog
    kill_switch: KillSwitch
    now: str = ""
    step: str = "starting"
    validator: TelemetryValidator = field(init=False)
    context_read: dict[str, Any] = field(default_factory=dict)
    verdicts: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnosis: dict[str, Any] | None = None
    notes: list[dict[str, Any]] = field(default_factory=list)
    incidents: dict[str, str] = field(default_factory=dict)  # kind -> incident_id
    alarms: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: int = 0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    started_monotonic: float = field(default_factory=time.monotonic)
    errors: list[dict[str, Any]] = field(default_factory=list)
    unresolved_ops: list[str] = field(default_factory=list)
    context_requested: bool = False
    blocked_proposals: list[dict[str, Any]] = field(default_factory=list)  # fed back to the planner
    stopped: bool = False
    planner_unavailable: bool = False
    last_confirmed_action: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        rules = dict(DEFAULT_RULES)
        if self.pinned is not None:
            rules.update(self.pinned.profile.telemetry.model_dump())
        self.validator = TelemetryValidator(rules)

    @property
    def policy_ready(self) -> bool:
        return self.pinned is not None and self.pinned.ready

    @property
    def policy_status(self) -> str:
        if self.pinned is None:
            return "missing"
        return "ready" if self.pinned.ready else "not_ready"

    @property
    def primary_unit(self) -> str:
        return self.scenario.primary_unit

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started_monotonic

    def check_alive(self, conn=None) -> None:
        """Raise RunStopped if the kill switch is engaged or a hard limit is exceeded."""
        if self.stopped or self.kill_switch.is_engaged(conn):
            raise RunStopped("kill switch engaged", "KILL_SWITCH_ACTIVE")
        limits = self.settings.limits
        if self.elapsed_seconds() > limits.max_run_seconds:
            raise RunStopped(f"run exceeded {limits.max_run_seconds}s", "LIMIT_RUNTIME")
        if self.cost_usd > limits.max_run_cost_usd:
            raise RunStopped(f"run cost exceeded ${limits.max_run_cost_usd}", "LIMIT_COST")

    def log(self, actor: str, kind: str, data: dict[str, Any], conn=None) -> dict[str, Any]:
        return self.audit.append(
            run_id=self.run_id, actor=actor, kind=kind, data=data, step=self.step, sim_time=self.now, conn=conn
        )

    def update_run_row(self) -> None:
        self.db.execute(
            "UPDATE runs SET current_step=?, sim_time=?, model_calls=?, tool_calls=?, input_tokens=?,"
            " output_tokens=?, cost_usd=? WHERE run_id=?",
            (self.step, self.now, self.model_calls, self.tool_calls, self.input_tokens, self.output_tokens,
             round(self.cost_usd, 6), self.run_id),
        )
