from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

from carpool_ab_arbiter.carpool_exp_registry.contracts import ArmBucketSpec, ExperimentLayerSpec
from carpool_ab_arbiter.core import ArbiterStoreConfig, run_read_query, run_write_tx
from .contracts import ArmTripVerdict, BreakerReconcileResult, TrippedArmState


def make_trip_key(layer_id: str, arm_id: str) -> str:
    return f"{layer_id}::{arm_id}"


def compute_noshow_rate(noshow_rides: int, completed_rides: int) -> tuple[float, bool]:
    """Compute bounded no-show ratio guarding zero completed rides."""
    if completed_rides <= 0:
        return 0.0, True
    rate = max(0.0, min(1.0, float(noshow_rides) / float(completed_rides)))
    return rate, False


def arm_impact_signature(layer_salt: str, arm: ArmBucketSpec) -> str:
    """Deterministic fingerprint of what the revision actually changes for an arm.

    The salt decides which traffic reaches the arm, the bucket range decides its
    traffic share, and logit_bias changes the treatment itself; layer order alone
    does not alter the arm's impact and therefore never releases a trip.
    """
    canonical = {
        "salt": layer_salt,
        "arm_id": arm.arm_id,
        "low_bps": arm.low_bps,
        "high_bps": arm.high_bps,
        "logit_bias": round(float(arm.logit_bias), 9),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _compute_trip_hash(trip_key: str, tripped: bool, noshow_rate: float, reason: str) -> str:
    return hashlib.sha256(
        f"{trip_key}:{int(tripped)}:{round(noshow_rate, 6)}:{reason}".encode("utf-8")
    ).hexdigest()


def record_breaker_transition(
    cfg: ArbiterStoreConfig,
    layer_id: str,
    arm_id: str,
    tripped: bool,
    noshow_rate: float,
    sample_count: int,
    reason: str,
    layer_revision: int = 0,
) -> TrippedArmState:
    trip_key = make_trip_key(layer_id, arm_id)
    now_ms = int(time.time() * 1000)
    trip_hash = _compute_trip_hash(trip_key, tripped, noshow_rate, reason)

    def _tx(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO breaker_trip_log (
                trip_key, layer_id, arm_id, tripped, noshow_rate,
                sample_count, reason, config_hash, tripped_ms, layer_revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trip_key,
                layer_id,
                arm_id,
                1 if tripped else 0,
                float(noshow_rate),
                int(sample_count),
                reason,
                trip_hash,
                now_ms,
                int(layer_revision),
            ),
        )

    run_write_tx(cfg, _tx)
    return TrippedArmState(
        trip_key=trip_key,
        layer_id=layer_id,
        arm_id=arm_id,
        tripped=tripped,
        noshow_rate=round(float(noshow_rate), 6),
        sample_count=int(sample_count),
        reason=reason,
        config_hash=trip_hash,
        tripped_ms=now_ms,
        layer_revision=int(layer_revision),
    )


def fetch_breaker_row(cfg: ArbiterStoreConfig, layer_id: str, arm_id: str) -> TrippedArmState | None:
    rows = run_read_query(
        cfg,
        "SELECT * FROM breaker_trip_log WHERE trip_key = ?",
        (make_trip_key(layer_id, arm_id),),
    )
    if not rows:
        return None
    return _row_to_trip_state(rows[0])


def reconcile_layer_trips(
    cfg: ArbiterStoreConfig,
    old_layer: ExperimentLayerSpec,
    new_layer: ExperimentLayerSpec,
) -> BreakerReconcileResult:
    """Adjudicate every active trip when a layer revision is published.

    - arm removed from the revision  -> trip retired (never left live)
    - arm impact signature unchanged -> trip carried onto the new revision
    - arm impact signature changed   -> trip released (no stale guardrail)
    """
    layer_id = new_layer.layer_id
    previous_revision = old_layer.revision
    next_revision = new_layer.revision
    old_arms = {a.arm_id: a for a in old_layer.arms}
    new_arms = {a.arm_id: a for a in new_layer.arms}
    now_ms = int(time.time() * 1000)

    active_rows = run_read_query(
        cfg,
        "SELECT * FROM breaker_trip_log WHERE layer_id = ? AND tripped = 1 ORDER BY trip_key ASC",
        (layer_id,),
    )

    verdicts: list[ArmTripVerdict] = []
    carried: list[str] = []
    released: list[str] = []
    retired: list[str] = []

    def _tx(conn: sqlite3.Connection) -> None:
        for raw in active_rows:
            row = _row_to_trip_state(raw)
            trip_key = row.trip_key
            new_arm = new_arms.get(row.arm_id)
            if new_arm is None:
                reason = "ARM_OFFLINE_TRIP_RETIRED"
                trip_hash = _compute_trip_hash(trip_key, False, row.noshow_rate, reason)
                conn.execute(
                    """
                    UPDATE breaker_trip_log
                    SET tripped = 0, reason = ?, config_hash = ?, tripped_ms = ?, layer_revision = ?
                    WHERE trip_key = ? AND tripped = 1
                    """,
                    (reason, trip_hash, now_ms, next_revision, trip_key),
                )
                retired.append(trip_key)
                verdicts.append(
                    ArmTripVerdict(
                        layer_id=layer_id,
                        arm_id=row.arm_id,
                        previous_revision=previous_revision,
                        next_revision=next_revision,
                        verdict="TRIP_RETIRED_ARM_OFFLINE",
                        impact_signature="",
                        reason=reason,
                    )
                )
                continue

            old_arm = old_arms.get(row.arm_id)
            sig_new = arm_impact_signature(new_layer.salt, new_arm)
            sig_old = arm_impact_signature(old_layer.salt, old_arm) if old_arm is not None else ""
            if old_arm is not None and sig_old == sig_new:
                # Same traffic identity and treatment: keep the guardrail live but bind it to the new revision.
                conn.execute(
                    "UPDATE breaker_trip_log SET layer_revision = ? WHERE trip_key = ?",
                    (next_revision, trip_key),
                )
                carried.append(trip_key)
                verdicts.append(
                    ArmTripVerdict(
                        layer_id=layer_id,
                        arm_id=row.arm_id,
                        previous_revision=previous_revision,
                        next_revision=next_revision,
                        verdict="TRIP_CARRIED_IMPACT_UNCHANGED",
                        impact_signature=sig_new,
                        reason="ARM_IMPACT_UNCHANGED_TRIP_CARRIED",
                    )
                )
            else:
                reason = "ARM_IMPACT_CHANGED_TRIP_RELEASED"
                trip_hash = _compute_trip_hash(trip_key, False, row.noshow_rate, reason)
                conn.execute(
                    """
                    UPDATE breaker_trip_log
                    SET tripped = 0, reason = ?, config_hash = ?, tripped_ms = ?, layer_revision = ?
                    WHERE trip_key = ? AND tripped = 1
                    """,
                    (reason, trip_hash, now_ms, next_revision, trip_key),
                )
                released.append(trip_key)
                verdicts.append(
                    ArmTripVerdict(
                        layer_id=layer_id,
                        arm_id=row.arm_id,
                        previous_revision=previous_revision,
                        next_revision=next_revision,
                        verdict="TRIP_RELEASED_IMPACT_CHANGED",
                        impact_signature=sig_new,
                        reason=reason,
                    )
                )

    if active_rows:
        run_write_tx(cfg, _tx)

    return BreakerReconcileResult(
        layer_id=layer_id,
        previous_revision=previous_revision,
        next_revision=next_revision,
        verdicts=verdicts,
        carried_trip_keys=carried,
        released_trip_keys=released,
        retired_trip_keys=retired,
    )


def load_active_trips(cfg: ArbiterStoreConfig) -> list[TrippedArmState]:
    rows = run_read_query(
        cfg,
        "SELECT * FROM breaker_trip_log WHERE tripped = 1 ORDER BY trip_key ASC",
    )
    return [_row_to_trip_state(r) for r in rows]


def load_all_breaker_states(cfg: ArbiterStoreConfig) -> list[TrippedArmState]:
    rows = run_read_query(cfg, "SELECT * FROM breaker_trip_log ORDER BY tripped_ms DESC")
    return [_row_to_trip_state(r) for r in rows]


def _row_to_trip_state(row: dict[str, Any]) -> TrippedArmState:
    return TrippedArmState(
        trip_key=str(row["trip_key"]),
        layer_id=str(row["layer_id"]),
        arm_id=str(row["arm_id"]),
        tripped=bool(row["tripped"]),
        noshow_rate=float(row["noshow_rate"]),
        sample_count=int(row["sample_count"]),
        reason=str(row["reason"]),
        config_hash=str(row["config_hash"]),
        tripped_ms=int(row["tripped_ms"]),
        layer_revision=int(row.get("layer_revision", 0) or 0),
    )
