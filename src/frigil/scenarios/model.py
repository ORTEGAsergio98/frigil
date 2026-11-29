"""Scenario data model. Scenarios are synthetic fixtures: units, fictional lots, a stream of
trigger events (readings, alarms, notes) and context signals that tools can read.

`expected` is used only by the evaluator after a run. It is never shown to the planner.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Unit:
    unit_id: str
    label: str
    role: str  # "primary" | "backup" | "neighbor"
    circuit_id: str | None
    capacity_doses: int | None


@dataclass
class Lot:
    lot_id: str
    unit_id: str
    product: str
    expiry: str
    doses: int
    supply_type: str


@dataclass
class Event:
    event_id: str
    kind: str  # "reading" | "alarm" | "note"
    sim_time: str
    payload: dict[str, Any]


@dataclass
class Scenario:
    scenario_id: str
    title: str
    description: str
    default_profile: str | None
    primary_unit: str
    units: list[Unit]
    lots: list[Lot]
    events: list[Event]
    context: dict[str, Any] = field(default_factory=dict)
    faults: dict[str, list[str]] = field(default_factory=dict)
    service_latency: dict[str, float] = field(default_factory=dict)
    expected: dict[str, Any] = field(default_factory=dict)
    seed: int = 0
    source: str = "synthetic"
    attribution: str | None = None
    # Optional (start, end) of the watch window, ISO-8601 UTC. When set, Frigil re-evaluates freshness at the
    # end of the window; when not set, silence after the last event is not treated as a failure.
    watch_window: tuple[str, str] | None = None

    def public_summary(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "title": self.title,
            "description": self.description,
            "default_profile": self.default_profile,
            "events": len(self.events),
            "source": self.source,
            "attribution": self.attribution,
            "watch_window": list(self.watch_window) if self.watch_window else None,
        }
