"""Simulated downstream services (ticketing, paging) with deterministic fault injection.

They write only to the local SQLite sandbox. Faults are scripted per scenario so failures
(unavailable, timeout after commit) are reproducible. Latency is a real `asyncio.sleep`, so
the kill switch can cancel a call that is in flight before it commits.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable


class ServiceUnavailable(Exception):
    """The service refused the call before doing anything (safe to retry)."""


class ServiceTimeout(Exception):
    """No response arrived. The effect may or may not have happened (OUTCOME_UNKNOWN)."""


class SimulatedService:
    def __init__(self, name: str, faults: list[str] | None, latency: float) -> None:
        self.name = name
        self.faults = list(faults or [])
        self.latency = latency
        self.calls = 0

    async def call(self, commit: Callable[[], Any]) -> Any:
        """Run `commit` (a synchronous DB transaction) after the simulated latency.

        Cancellation during the sleep means nothing was committed.
        """
        fault = self.faults[self.calls] if self.calls < len(self.faults) else None
        self.calls += 1
        await asyncio.sleep(self.latency)
        if fault == "unavailable":
            raise ServiceUnavailable(f"{self.name}: 503 service unavailable (simulated)")
        result = commit()
        if fault == "timeout_after_commit":
            raise ServiceTimeout(f"{self.name}: response timed out after the request was sent (simulated)")
        return result


class ServiceRegistry:
    def __init__(self, faults: dict[str, list[str]], latency: dict[str, float]) -> None:
        self._faults = faults
        self._latency = latency
        self._services: dict[str, SimulatedService] = {}

    def get(self, kind: str, channel: str | None = None) -> SimulatedService:
        key = f"{kind}:{channel}" if channel else kind
        if key not in self._services:
            faults = self._faults.get(key) or (self._faults.get(kind) if not channel else None)
            self._services[key] = SimulatedService(key, faults, self._latency.get(kind, 0.35))
        return self._services[key]
