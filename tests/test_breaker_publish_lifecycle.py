from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from carpool_ab_arbiter import CarpoolAbEngine
from carpool_ab_arbiter.carpool_exp_registry import CarpoolExpRegistryService
from carpool_ab_arbiter.core import ArbiterStoreError, BreakerResetConflictError
from carpool_ab_arbiter.noshow_guard_breaker import NoshowGuardBreakerService
from carpool_ab_arbiter.noshow_guard_breaker.breaker_state import arm_impact_signature


SEAT_LAYER = "layer_seat_pricing"
TRIP_ARM = "treat_dynamic_split"
BASELINE_ARM = "control_base"

# Exact replica of the seeded layer_seat_pricing arms, including logit_bias values,
# so republishing it is a genuine no-impact change apart from layer_order.
SEEDED_SEAT_ARMS = [
    {"arm_id": "control_base", "low_bps": 0, "high_bps": 5000, "is_baseline": True, "logit_bias": 0.0},
    {"arm_id": "treat_dynamic_split", "low_bps": 5000, "high_bps": 8000, "is_baseline": False, "logit_bias": 0.15},
    {"arm_id": "treat_early_bird", "low_bps": 8000, "high_bps": 10000, "is_baseline": False, "logit_bias": -0.05},
]


def _seat_pricing_layer(
    arms: list[dict[str, int | bool]],
    salt: str = "salt_seat_pricing_2026",
    layer_order: int = 1,
) -> dict:
    return {
        "layer_id": SEAT_LAYER,
        "layer_order": layer_order,
        "salt": salt,
        "arms": arms,
    }


DEFAULT_TWO_ARMS = [
    {"arm_id": "control_base", "low_bps": 0, "high_bps": 5000, "is_baseline": True},
    {"arm_id": "treat_dynamic_split", "low_bps": 5000, "high_bps": 10000, "is_baseline": False},
]


class TestBreakerLowFlowLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lifecycle.db"
        self.registry = CarpoolExpRegistryService(self.db_path)
        self.registry.ensure_initialized()
        self.breaker = NoshowGuardBreakerService(self.db_path, self.registry, 0.12, 20)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trip(self) -> None:
        out = self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        self.assertTrue(out.state.tripped)

    def test_low_flow_after_trip_preserves_breaker_without_new_record(self) -> None:
        self._trip()
        rows_before = self.breaker.all_states()
        tripped_before = self.breaker.active_trips()
        self.assertEqual(len(tripped_before), 1)
        original = tripped_before[0]

        # Zero completed rides and a trickle of residual completions both report low flow.
        for completed, noshow in ((0, 0), (3, 1), (19, 19)):
            out = self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed, noshow)
            self.assertEqual(out.action_taken, "HOLD_LOW_FLOW_TRIP_PRESERVED")
            self.assertFalse(out.record_written)
            self.assertTrue(out.state.tripped)
            self.assertEqual(out.state.config_hash, original.config_hash)
            self.assertEqual(out.state.tripped_ms, original.tripped_ms)
            self.assertEqual(out.fallback_target_arm, BASELINE_ARM)

        # Insufficient samples cannot withdraw an active trip, and no extra rows were written.
        self.assertEqual(len(self.breaker.active_trips()), 1)
        self.assertEqual(len(self.breaker.all_states()), len(rows_before))

    def test_sufficient_healthy_samples_still_release_trip(self) -> None:
        self._trip()
        out = self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=2)
        self.assertFalse(out.state.tripped)
        self.assertEqual(out.action_taken, "HEALTHY_CONTINUE")
        self.assertEqual(self.breaker.active_trips(), [])

    def test_evaluate_unknown_arm_rejected_without_row(self) -> None:
        with self.assertRaises(ArbiterStoreError):
            self.breaker.evaluate_arm(SEAT_LAYER, "ghost_arm", completed_rides=100, noshow_rides=90)
        self.assertEqual(
            [s for s in self.breaker.all_states() if s.arm_id == "ghost_arm"],
            [],
        )

    def test_reset_unknown_arm_rejected_without_row(self) -> None:
        with self.assertRaises(ArbiterStoreError):
            self.breaker.reset_arm(SEAT_LAYER, "ghost_arm")
        self.assertEqual(
            [s for s in self.breaker.all_states() if s.arm_id == "ghost_arm"],
            [],
        )


class TestBreakerPublishReconcile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "publish.db"
        self.engine = CarpoolAbEngine(self.db_path)
        self.registry = self.engine.registry
        self.breaker = self.engine.breaker

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trip_dynamic_split(self) -> str:
        out = self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        self.assertTrue(out.state.tripped)
        return out.state.config_hash

    def _publish(self, arms: list[dict], salt: str = "salt_seat_pricing_2026", layer_order: int = 1) -> dict:
        return self.engine.publish_layer_config(
            _seat_pricing_layer(arms, salt=salt, layer_order=layer_order),
            expected_revision=self.registry.get_layer(SEAT_LAYER).revision,
        )

    def test_trip_carried_when_arm_impact_unchanged_including_layer_order(self) -> None:
        trip_hash = self._trip_dynamic_split()
        old_sig = arm_impact_signature(
            self.registry.get_layer(SEAT_LAYER).salt,
            next(a for a in self.registry.get_layer(SEAT_LAYER).arms if a.arm_id == TRIP_ARM),
        )
        # Identical arm spec; only layer_order moves, which does not change the arm's impact.
        res = self._publish(
            [dict(arm) for arm in SEEDED_SEAT_ARMS],
            layer_order=9,
        )
        reconcile = res["breaker_reconcile"]
        self.assertEqual(reconcile["carried_trip_keys"], [f"{SEAT_LAYER}::{TRIP_ARM}"])
        self.assertEqual(reconcile["released_trip_keys"], [])
        self.assertEqual(reconcile["retired_trip_keys"], [])
        verdict = reconcile["verdicts"][0]
        self.assertEqual(verdict["verdict"], "TRIP_CARRIED_IMPACT_UNCHANGED")
        self.assertEqual(verdict["impact_signature"], old_sig)

        active = self.breaker.active_trips()
        self.assertEqual(len(active), 1)
        state = active[0]
        self.assertTrue(state.tripped)
        # Carried trip keeps its original fingerprint/timing but is bound to the new revision.
        self.assertEqual(state.config_hash, trip_hash)
        self.assertEqual(state.layer_revision, self.registry.get_layer(SEAT_LAYER).revision)

    def test_trip_released_when_bucket_changes(self) -> None:
        self._trip_dynamic_split()
        res = self._publish(
            [
                {"arm_id": "control_base", "low_bps": 0, "high_bps": 4000, "is_baseline": True},
                {"arm_id": "treat_dynamic_split", "low_bps": 4000, "high_bps": 10000, "is_baseline": False},
            ]
        )
        reconcile = res["breaker_reconcile"]
        self.assertEqual(reconcile["released_trip_keys"], [f"{SEAT_LAYER}::{TRIP_ARM}"])
        self.assertEqual(reconcile["verdicts"][0]["verdict"], "TRIP_RELEASED_IMPACT_CHANGED")
        self.assertEqual(self.breaker.active_trips(), [])
        row = self.breaker.all_states()[0]
        self.assertEqual(row.reason, "ARM_IMPACT_CHANGED_TRIP_RELEASED")
        self.assertFalse(row.tripped)

    def test_trip_released_when_salt_changes(self) -> None:
        self._trip_dynamic_split()
        res = self._publish(
            [dict(arm) for arm in SEEDED_SEAT_ARMS],
            salt="salt_seat_pricing_2027_rotated",
        )
        self.assertEqual(
            res["breaker_reconcile"]["verdicts"][0]["verdict"],
            "TRIP_RELEASED_IMPACT_CHANGED",
        )
        self.assertEqual(self.breaker.active_trips(), [])

    def test_trip_released_when_logit_bias_changes(self) -> None:
        self._trip_dynamic_split()
        res = self._publish(
            [
                {"arm_id": "control_base", "low_bps": 0, "high_bps": 5000, "is_baseline": True, "logit_bias": 0.0},
                {
                    "arm_id": "treat_dynamic_split",
                    "low_bps": 5000,
                    "high_bps": 8000,
                    "is_baseline": False,
                    "logit_bias": 0.4,
                },
                {"arm_id": "treat_early_bird", "low_bps": 8000, "high_bps": 10000, "is_baseline": False, "logit_bias": -0.05},
            ]
        )
        self.assertEqual(
            res["breaker_reconcile"]["verdicts"][0]["verdict"],
            "TRIP_RELEASED_IMPACT_CHANGED",
        )
        self.assertEqual(self.breaker.active_trips(), [])

    def test_trip_retired_when_arm_goes_offline_and_never_stays_live(self) -> None:
        self._trip_dynamic_split()
        res = self._publish(
            [
                {"arm_id": "control_base", "low_bps": 0, "high_bps": 7000, "is_baseline": True},
                {"arm_id": "treat_early_bird", "low_bps": 7000, "high_bps": 10000, "is_baseline": False},
            ]
        )
        reconcile = res["breaker_reconcile"]
        self.assertEqual(reconcile["retired_trip_keys"], [f"{SEAT_LAYER}::{TRIP_ARM}"])
        self.assertEqual(reconcile["verdicts"][0]["verdict"], "TRIP_RETIRED_ARM_OFFLINE")
        self.assertEqual(self.breaker.active_trips(), [])
        retired = next(s for s in self.breaker.all_states() if s.arm_id == TRIP_ARM)
        self.assertFalse(retired.tripped)
        self.assertEqual(retired.reason, "ARM_OFFLINE_TRIP_RETIRED")

        # Routing must not keep a live guardrail for the offline arm nor log fallback traffic for it.
        snap = self.registry.snapshot()
        plan = self.engine.router.build_route_plan("req_after_offline", snap, [], self.breaker.active_trips())
        directive = next(d for d in plan.directives if d.layer_id == SEAT_LAYER)
        self.assertEqual(directive.tripped_arms, [])
        decision = self.engine.assign_ride_request(
            {"request_id": "ride_after_offline", "passenger_id": "pax_off", "corridor": "BJ-TJ"}
        )
        seat_assignment = next(
            a for a in decision["decision"]["assignments"] if a["layer_id"] == SEAT_LAYER
        )
        self.assertFalse(seat_assignment["was_tripped_fallback"])
        self.assertNotIn("BREAKER_TRIPPED", seat_assignment["assignment_mode"])

    def test_mixed_reconcile_carries_survivor_and_retires_removed_arm(self) -> None:
        self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        self.breaker.evaluate_arm(SEAT_LAYER, "treat_early_bird", completed_rides=100, noshow_rides=30)
        self.assertEqual(len(self.breaker.active_trips()), 2)

        res = self._publish(
            [
                {"arm_id": "control_base", "low_bps": 0, "high_bps": 5000, "is_baseline": True, "logit_bias": 0.0},
                {"arm_id": "treat_dynamic_split", "low_bps": 5000, "high_bps": 8000, "is_baseline": False, "logit_bias": 0.15},
                {"arm_id": "treat_legacy_offline", "low_bps": 8000, "high_bps": 10000, "is_baseline": False, "logit_bias": -0.05},
            ]
        )
        reconcile = res["breaker_reconcile"]
        self.assertEqual(reconcile["carried_trip_keys"], [f"{SEAT_LAYER}::{TRIP_ARM}"])
        self.assertEqual(reconcile["retired_trip_keys"], [f"{SEAT_LAYER}::treat_early_bird"])
        active = self.breaker.active_trips()
        self.assertEqual([t.arm_id for t in active], [TRIP_ARM])

    def test_first_publish_of_new_layer_has_no_reconcile(self) -> None:
        res = self.engine.publish_layer_config(
            {
                "layer_id": "layer_brand_new",
                "layer_order": 3,
                "salt": "salt_brand_new",
                "arms": [
                    {"arm_id": "nb_control", "low_bps": 0, "high_bps": 10000, "is_baseline": True},
                ],
            },
            expected_revision=0,
        )
        self.assertIsNone(res["breaker_reconcile"])
        self.assertEqual(self.breaker.active_trips(), [])


class TestBreakerResetCAS(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "reset.db"
        self.registry = CarpoolExpRegistryService(self.db_path)
        self.registry.ensure_initialized()
        self.breaker = NoshowGuardBreakerService(self.db_path, self.registry, 0.12, 20)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reset_uses_config_revision_and_rejects_stale_revision(self) -> None:
        self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        current_rev = self.registry.get_layer(SEAT_LAYER).revision
        with self.assertRaises(BreakerResetConflictError):
            self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=current_rev + 5)
        # Stale reset must not have touched the live trip.
        self.assertEqual(len(self.breaker.active_trips()), 1)

        ok = self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=current_rev)
        self.assertEqual(ok.action_taken, "RESET_TO_ACTIVE")
        self.assertFalse(ok.noop)
        self.assertFalse(ok.state.tripped)
        self.assertEqual(self.breaker.active_trips(), [])

    def test_repeated_reset_is_idempotent_and_adds_no_rows(self) -> None:
        self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        rev = self.registry.get_layer(SEAT_LAYER).revision
        self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=rev)
        row_count_after_first = len(self.breaker.all_states())

        again = self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=rev)
        self.assertTrue(again.noop)
        self.assertEqual(again.action_taken, "RESET_NOOP_ALREADY_INACTIVE")
        self.assertEqual(len(self.breaker.all_states()), row_count_after_first)

        third = self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM)
        self.assertTrue(third.noop)
        self.assertEqual(len(self.breaker.all_states()), row_count_after_first)

    def test_reset_does_not_overwrite_newer_trip(self) -> None:
        first = self.breaker.evaluate_arm(
            SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30, reason="first_spike"
        )
        # A fresh trip with different telemetry replaces the fingerprint while staying on the same revision.
        second = self.breaker.evaluate_arm(
            SEAT_LAYER, TRIP_ARM, completed_rides=120, noshow_rides=40, reason="second_spike"
        )
        self.assertNotEqual(first.state.config_hash, second.state.config_hash)

        with self.assertRaises(BreakerResetConflictError):
            self.breaker.reset_arm(
                SEAT_LAYER,
                TRIP_ARM,
                expected_revision=self.registry.get_layer(SEAT_LAYER).revision,
                expected_config_hash=first.state.config_hash,
            )
        # The newer trip remains live and untouched.
        active = self.breaker.active_trips()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].config_hash, second.state.config_hash)

    def test_reset_after_publish_follows_carried_revision(self) -> None:
        engine = CarpoolAbEngine(self.db_path)
        self.breaker.evaluate_arm(SEAT_LAYER, TRIP_ARM, completed_rides=100, noshow_rides=30)
        # No-impact re-publish (only layer_order moves) carries the trip onto revision 2.
        engine.publish_layer_config(
            _seat_pricing_layer(
                [dict(arm) for arm in SEEDED_SEAT_ARMS],
                layer_order=2,
            ),
            expected_revision=1,
        )
        carried = self.breaker.active_trips()[0]
        self.assertEqual(carried.layer_revision, 2)

        # Reset bound to the stale revision loses the race; the carried trip stays live.
        with self.assertRaises(BreakerResetConflictError):
            self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=1)
        ok = self.breaker.reset_arm(SEAT_LAYER, TRIP_ARM, expected_revision=2)
        self.assertEqual(ok.action_taken, "RESET_TO_ACTIVE")


if __name__ == "__main__":
    unittest.main()
