"""Versioned, synthetic policy profiles.

A profile is loaded from `policies/*.json`, validated in code, hashed and pinned to a run.
Nothing the agent reads (notes, files, model output) can create or change a profile.
All temperature/duration values in the shipped profiles are SYNTHETIC test parameters,
not clinical thresholds and not the rules of any real country, programme or product.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from frigil.security import canonical_json


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(_Strict):
    jurisdiction: str
    facility_type: str
    supply_type: str
    products: list[str]


class Source(_Strict):
    title: str
    note: str


class Approval(_Strict):
    reviewed_by: str
    approved_at: date
    review_due: date
    sources: list[Source]


class TelemetryRules(_Strict):
    expected_interval_min: int = Field(gt=0, le=60)
    gap_factor: float = Field(ge=1.0, le=10.0)
    plausible_min_c: float
    plausible_max_c: float
    stuck_readings: int = Field(ge=3, le=50)


class ExcursionRules(_Strict):
    range_low_c: float
    range_high_c: float
    incident_persistence_min: int = Field(gt=0)
    cumulative_budget_min: int = Field(gt=0)
    recovery_min: int = Field(gt=0)
    freeze_sensitive: bool
    quarantine_on_incident: bool

    @model_validator(mode="after")
    def _check(self) -> "ExcursionRules":
        if self.range_low_c >= self.range_high_c:
            raise ValueError("range_low_c must be below range_high_c")
        if self.cumulative_budget_min < self.incident_persistence_min:
            raise ValueError("cumulative_budget_min must be >= incident_persistence_min")
        return self


class DiagnosisRules(_Strict):
    min_independent_sources: int = Field(ge=1, le=5)


class ActionRules(_Strict):
    quarantine_enabled: bool
    preventive_quarantine_on_uncertain: bool
    transfer_enabled: bool
    backup_min_inrange_min: int = Field(ge=5)


class Escalation(_Strict):
    ticket_queue: str
    notice_channel: str
    notice_recipients: list[str] = Field(min_length=1)
    fallback_channel: str | None = None

    @model_validator(mode="after")
    def _sandbox_only(self) -> "Escalation":
        targets = [self.ticket_queue, self.notice_channel, *(self.notice_recipients)]
        if self.fallback_channel:
            targets.append(self.fallback_channel)
        for t in [self.ticket_queue, self.notice_channel, self.fallback_channel]:
            if t and not t.startswith("sandbox://"):
                raise ValueError(f"escalation target must be a sandbox:// channel: {t}")
        for r in self.notice_recipients:
            if not r.startswith("role:"):
                raise ValueError("notice recipients must be fictional role identifiers (role:...)")
        return self


class PolicyProfile(_Strict):
    profile_id: str
    version: str
    status: Literal["draft", "approved", "stale", "suspended"]
    synthetic: bool
    label: str
    scope: Scope
    approval: Approval
    timezone: str
    telemetry: TelemetryRules
    excursion: ExcursionRules
    diagnosis: DiagnosisRules
    actions: ActionRules
    escalation: Escalation

    @model_validator(mode="after")
    def _must_be_synthetic(self) -> "PolicyProfile":
        if not self.synthetic:
            raise ValueError("this prototype only accepts profiles labelled synthetic=true")
        if self.telemetry.plausible_min_c >= self.telemetry.plausible_max_c:
            raise ValueError("plausible range is inverted")
        return self

    @property
    def ref(self) -> str:
        return f"{self.profile_id}@{self.version}"


class PinnedProfile(BaseModel):
    """A profile as pinned to a run: the parsed model plus its content hash and readiness."""

    profile: PolicyProfile
    sha256: str
    ready: bool
    not_ready_reasons: list[str]

    def summary(self) -> dict:
        return {
            "profile_id": self.profile.profile_id,
            "version": self.profile.version,
            "sha256": self.sha256,
            "status": self.profile.status,
            "ready": self.ready,
            "not_ready_reasons": self.not_ready_reasons,
            "synthetic": self.profile.synthetic,
            "label": self.profile.label,
        }


class PolicyRegistry:
    """Loads profiles from disk once. Invalid files are reported, never partially used."""

    def __init__(self, directory: Path, today: date | None = None) -> None:
        self.directory = directory
        self.today = today or date.today()
        self.profiles: dict[str, PinnedProfile] = {}
        self.load_errors: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        for path in sorted(self.directory.glob("*.json")):
            raw = path.read_bytes()
            try:
                data = json.loads(raw.decode("utf-8"))
                profile = PolicyProfile.model_validate(data)
            except Exception as exc:  # validation errors keep the profile out entirely
                self.load_errors[path.name] = str(exc)[:500]
                continue
            digest = hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()
            reasons: list[str] = []
            if profile.status != "approved":
                reasons.append(f"profile status is '{profile.status}', not 'approved'")
            if profile.approval.review_due < self.today:
                reasons.append(f"review was due {profile.approval.review_due.isoformat()} (stale)")
            self.profiles[profile.profile_id] = PinnedProfile(
                profile=profile, sha256=digest, ready=not reasons, not_ready_reasons=reasons
            )

    def get(self, profile_id: str | None) -> PinnedProfile | None:
        if not profile_id:
            return None
        return self.profiles.get(profile_id)

    def listing(self) -> list[dict]:
        return [p.summary() for p in self.profiles.values()]
