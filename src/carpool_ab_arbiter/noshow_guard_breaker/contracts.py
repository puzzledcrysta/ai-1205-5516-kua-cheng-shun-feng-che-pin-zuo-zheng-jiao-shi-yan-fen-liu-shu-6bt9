from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TrippedArmState:
    trip_key: str
    layer_id: str
    arm_id: str
    tripped: bool
    noshow_rate: float
    sample_count: int
    reason: str
    config_hash: str
    tripped_ms: int
    layer_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_key": self.trip_key,
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "tripped": self.tripped,
            "noshow_rate": self.noshow_rate,
            "sample_count": self.sample_count,
            "reason": self.reason,
            "config_hash": self.config_hash,
            "tripped_ms": self.tripped_ms,
            "layer_revision": self.layer_revision,
        }


@dataclass(frozen=True)
class BreakerEvalOutcome:
    state: TrippedArmState
    action_taken: str
    fallback_target_arm: str
    new_global_config_hash: str
    record_written: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.to_dict(),
            "action_taken": self.action_taken,
            "fallback_target_arm": self.fallback_target_arm,
            "new_global_config_hash": self.new_global_config_hash,
            "record_written": self.record_written,
        }


@dataclass(frozen=True)
class ArmTripVerdict:
    """Per-arm adjudication of a pre-existing trip when a layer revision is published."""

    layer_id: str
    arm_id: str
    previous_revision: int
    next_revision: int
    verdict: str
    impact_signature: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm_id": self.arm_id,
            "previous_revision": self.previous_revision,
            "next_revision": self.next_revision,
            "verdict": self.verdict,
            "impact_signature": self.impact_signature,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BreakerReconcileResult:
    layer_id: str
    previous_revision: int
    next_revision: int
    verdicts: list[ArmTripVerdict] = field(default_factory=list)
    carried_trip_keys: list[str] = field(default_factory=list)
    released_trip_keys: list[str] = field(default_factory=list)
    retired_trip_keys: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "previous_revision": self.previous_revision,
            "next_revision": self.next_revision,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "carried_trip_keys": list(self.carried_trip_keys),
            "released_trip_keys": list(self.released_trip_keys),
            "retired_trip_keys": list(self.retired_trip_keys),
        }


@dataclass(frozen=True)
class BreakerResetResult:
    state: TrippedArmState
    action_taken: str
    noop: bool
    new_global_config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.to_dict(),
            "action_taken": self.action_taken,
            "noop": self.noop,
            "new_global_config_hash": self.new_global_config_hash,
        }
