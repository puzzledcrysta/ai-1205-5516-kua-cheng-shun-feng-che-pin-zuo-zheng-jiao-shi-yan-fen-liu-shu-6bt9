from __future__ import annotations

import sqlite3
from pathlib import Path

from carpool_ab_arbiter.carpool_exp_registry import CarpoolExpRegistryService
from carpool_ab_arbiter.carpool_exp_registry.contracts import ExperimentLayerSpec
from carpool_ab_arbiter.core import (
    ArbiterStoreConfig,
    ArbiterStoreError,
    BreakerResetConflictError,
    run_write_tx,
)
from .breaker_state import (
    compute_noshow_rate,
    fetch_breaker_row,
    load_active_trips,
    load_all_breaker_states,
    reconcile_layer_trips,
    record_breaker_transition,
)
from .contracts import (
    BreakerEvalOutcome,
    BreakerReconcileResult,
    BreakerResetResult,
    TrippedArmState,
)


class NoshowGuardBreakerService:
    """Monitors intercity carpool no-show rate and auto-trips arms to baseline."""

    def __init__(
        self,
        db_path: str | Path,
        registry: CarpoolExpRegistryService,
        noshow_threshold: float = 0.12,
        min_samples: int = 20,
    ) -> None:
        self.cfg = ArbiterStoreConfig.from_path(db_path)
        self.registry = registry
        self.noshow_threshold = float(noshow_threshold)
        self.min_samples = max(1, int(min_samples))

    @staticmethod
    def _require_arm(layer: ExperimentLayerSpec, arm_id: str) -> None:
        # Unknown/offline arms can neither be tripped nor reset: no live breaker, no new ledger row.
        if not any(a.arm_id == arm_id for a in layer.arms):
            raise ArbiterStoreError(
                f"Unknown or offline experiment arm {arm_id!r} in layer {layer.layer_id!r}"
            )

    def evaluate_arm(
        self,
        layer_id: str,
        arm_id: str,
        completed_rides: int,
        noshow_rides: int,
        reason: str = "noshow_guardrail",
    ) -> BreakerEvalOutcome:
        layer = self.registry.get_layer(layer_id)
        self._require_arm(layer, arm_id)
        baseline_id = layer.baseline_arm().arm_id
        rate, zero_guarded = compute_noshow_rate(noshow_rides, completed_rides)
        active = fetch_breaker_row(self.cfg, layer_id, arm_id)

        if zero_guarded or completed_rides < self.min_samples:
            if active is not None and active.tripped:
                # Monitoring only reports zero orders or a trickle of residual completions while
                # the breaker is live: insufficient samples must never withdraw an active trip,
                # and no extra transition row is written for the same low-flow telemetry.
                return BreakerEvalOutcome(
                    state=active,
                    action_taken="HOLD_LOW_FLOW_TRIP_PRESERVED",
                    fallback_target_arm=baseline_id,
                    new_global_config_hash=self.registry.snapshot().global_config_hash,
                    record_written=False,
                )
            state = record_breaker_transition(
                self.cfg,
                layer_id=layer_id,
                arm_id=arm_id,
                tripped=False,
                noshow_rate=rate,
                sample_count=completed_rides,
                reason="INSUFFICIENT_SAMPLES_HOLD",
                layer_revision=layer.revision,
            )
            snap = self.registry.snapshot()
            return BreakerEvalOutcome(
                state=state,
                action_taken="HOLD_INSUFFICIENT_SAMPLES",
                fallback_target_arm=arm_id,
                new_global_config_hash=snap.global_config_hash,
            )

        if arm_id == baseline_id:
            state = record_breaker_transition(
                self.cfg,
                layer_id=layer_id,
                arm_id=arm_id,
                tripped=False,
                noshow_rate=rate,
                sample_count=completed_rides,
                reason="BASELINE_ARM_PROTECTED",
                layer_revision=layer.revision,
            )
            snap = self.registry.snapshot()
            return BreakerEvalOutcome(
                state=state,
                action_taken="BASELINE_EXEMPT",
                fallback_target_arm=baseline_id,
                new_global_config_hash=snap.global_config_hash,
            )

        should_trip = rate > self.noshow_threshold
        state = record_breaker_transition(
            self.cfg,
            layer_id=layer_id,
            arm_id=arm_id,
            tripped=should_trip,
            noshow_rate=rate,
            sample_count=completed_rides,
            reason=reason if should_trip else "HEALTHY_WITHIN_BUDGET",
            layer_revision=layer.revision,
        )
        snap = self.registry.snapshot()
        return BreakerEvalOutcome(
            state=state,
            action_taken="TRIPPED_TO_CONTROL" if should_trip else "HEALTHY_CONTINUE",
            fallback_target_arm=baseline_id if should_trip else arm_id,
            new_global_config_hash=snap.global_config_hash,
        )

    def reconcile_on_publish(
        self,
        old_layer: ExperimentLayerSpec,
        new_layer: ExperimentLayerSpec,
    ) -> BreakerReconcileResult:
        """Carry, release, or retire pre-existing trips according to the real impact of the new revision."""
        return reconcile_layer_trips(self.cfg, old_layer=old_layer, new_layer=new_layer)

    def reset_arm(
        self,
        layer_id: str,
        arm_id: str,
        expected_revision: int | None = None,
        expected_config_hash: str | None = None,
    ) -> BreakerResetResult:
        """Optimistic manual recovery.

        Concurrency is governed by the layer config revision: a reset targeting a stale
        revision, or a trip produced after the caller read its fingerprint, is rejected.
        Repeated reset calls are idempotent no-ops and never insert extra rows.
        """
        layer = self.registry.get_layer(layer_id)
        self._require_arm(layer, arm_id)
        current_revision = layer.revision
        if expected_revision is not None and int(expected_revision) != current_revision:
            raise BreakerResetConflictError(
                f"Reset revision stale for {layer_id}::{arm_id}: "
                f"expected {expected_revision}, current {current_revision}"
            )

        existing = fetch_breaker_row(self.cfg, layer_id, arm_id)
        if existing is None or not existing.tripped:
            state = existing or record_breaker_transition(
                self.cfg,
                layer_id=layer_id,
                arm_id=arm_id,
                tripped=False,
                noshow_rate=0.0,
                sample_count=0,
                reason="MANUAL_RECOVERY_RESET",
                layer_revision=current_revision,
            )
            return BreakerResetResult(
                state=state,
                action_taken="RESET_NOOP_ALREADY_INACTIVE",
                noop=True,
                new_global_config_hash=self.registry.snapshot().global_config_hash,
            )

        if expected_revision is None and existing.layer_revision != current_revision:
            raise BreakerResetConflictError(
                f"Reset revision stale for {layer_id}::{arm_id}: "
                f"trip bound to revision {existing.layer_revision}, current {current_revision}"
            )
        if expected_config_hash is not None and expected_config_hash != existing.config_hash:
            raise BreakerResetConflictError(
                f"Reset target changed for {layer_id}::{arm_id}: "
                f"expected trip fingerprint {expected_config_hash}, actual {existing.config_hash}"
            )

        trip_key = existing.trip_key
        match_count: list[int] = []

        def _tx(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT * FROM breaker_trip_log WHERE trip_key = ?",
                (trip_key,),
            ).fetchone()
            if row is None or not bool(row["tripped"]):
                # Another worker won the reset first: nothing to overwrite.
                match_count.append(0)
                return
            bound_revision = int(row["layer_revision"])
            if bound_revision != current_revision:
                raise BreakerResetConflictError(
                    f"Reset lost the revision race for {trip_key}: "
                    f"trip at revision {bound_revision}, current {current_revision}"
                )
            fingerprint = str(row["config_hash"])
            if expected_config_hash is not None and expected_config_hash != fingerprint:
                raise BreakerResetConflictError(
                    f"Reset lost the trip race for {trip_key}: fingerprint changed to {fingerprint}"
                )
            cur = conn.execute(
                """
                UPDATE breaker_trip_log
                SET tripped = 0, noshow_rate = 0.0, sample_count = 0,
                    reason = 'MANUAL_RECOVERY_RESET', layer_revision = ?
                WHERE trip_key = ? AND tripped = 1
                """,
                (current_revision, trip_key),
            )
            match_count.append(int(cur.rowcount))

        run_write_tx(self.cfg, _tx)
        refreshed = fetch_breaker_row(self.cfg, layer_id, arm_id)
        if refreshed is None:
            raise ArbiterStoreError(f"Breaker row vanished during reset for {trip_key}")
        if match_count[0] == 0:
            # Duplicate execution: the trip had already been cleared by a concurrent identical reset.
            return BreakerResetResult(
                state=refreshed,
                action_taken="RESET_NOOP_ALREADY_INACTIVE",
                noop=True,
                new_global_config_hash=self.registry.snapshot().global_config_hash,
            )
        return BreakerResetResult(
            state=refreshed,
            action_taken="RESET_TO_ACTIVE",
            noop=False,
            new_global_config_hash=self.registry.snapshot().global_config_hash,
        )

    def active_trips(self) -> list[TrippedArmState]:
        return load_active_trips(self.cfg)

    def all_states(self) -> list[TrippedArmState]:
        return load_all_breaker_states(self.cfg)
