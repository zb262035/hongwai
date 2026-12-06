"""Validate A1 shared data; A3 adapters will execute it against both authorities.

Deliberately stdlib-only, with no application imports or hardware/model access.
"""

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "docs" / "contracts"
TARGETS = {"program", "layout", "presentation", "ir"}
CATEGORIES = {
    "disarm_rearm_advances_generations_and_invalidates_queued_auto",
    "supervisor_rotate_session_disarms_and_rejects_old_recognition",
    "fence_expiry_bounds_delayed_delivery_even_with_zero_capture_age",
    "capture_age_exceeds_ttl_rejected",
    "strict_missing_fence_fields_rejected",
    "manual_bypasses_disarm_lock_suppression_and_bumps_generation",
    "ir_irreversible_commit_survives_disarm_and_owner_reports_result",
    "ir_wrong_reporter_or_timeout_transitions_to_unknown",
    "request_id_idempotent_replay_and_conflict",
    "utterance_dedup_canonical_keys_and_failure_keeps_dedup",
    "mark_executing_rechecks_disarm_lock_generation_and_fence_expiry",
    "per_target_lock_isolation_and_observed_state_separation",
}
OP_FIELDS = {
    "arm": set(),
    "disarm": set(),
    "rotate_recognition_session": {"recognition_session_id"},
    "issue_fence": {"fence_id", "ttl_ms"},
    "manual_lock": {"target"},
    "manual_override": {"target", "suppress_ms"},
    "resume_auto": {"target"},
    "submit": {"action_id", "request_id", "target", "source", "action_kind",
               "desired_state"},
    "mark_executing": {"action_id"},
    "report_result": {"action_id", "reporter_session_id", "outcome", "reason",
                      "observed_state"},
    "expire_inflight": set(),
    "update_observed_state": {"target", "observed_state"},
    "get_receipt": {"action_id"},
    "snapshot": set(),
}
AUTO_FIELDS = {"utterance_id", "ttl_ms", "capture_age_ms", "boot_epoch",
               "recognition_session_id", "fence_id", "expected_generation"}
FENCE_FIELDS = {"boot_epoch", "recognition_session_id", "fence_id",
                "expected_generation"}
STATUSES = {"ok", "accepted", "rejected", "executing", "completed", "failed",
            "unknown"}
EXPECT_REQUIRED = {"status", "reason", "generation", "armed",
                   "recognition_session_id"}
EXPECT_OPTIONAL = {"action_id", "receipt_generation", "observed_state", "fence",
                   "locked", "receipts"}


def unique_object(pairs):
    """Do not let Python silently hide duplicate JSON members from Rust runners."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member: " + key)
        result[key] = value
    return result


class ContractVectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(
            (CONTRACTS / "control_authority_vectors.json").read_text(encoding="utf-8"),
            object_pairs_hook=unique_object,
        )

    def integer(self, value, minimum=None):
        self.assertIs(type(value), int)  # bool is not a timestamp/generation
        if minimum is not None:
            self.assertGreaterEqual(value, minimum)
        self.assertLessEqual(abs(value), 2**53 - 1)

    def identifier(self, value):
        self.assertIsInstance(value, str)
        self.assertTrue(value)

    def target_map(self, value, value_type):
        self.assertIsInstance(value, dict)
        self.assertEqual(set(value), TARGETS)
        for item in value.values():
            self.assertIs(type(item), value_type)
            if value_type is int:
                self.integer(item, 0)

    def test_schema_and_exact_scenario_coverage(self):
        self.assertEqual(set(self.data), {"schema_version", "scenarios"})
        self.assertIs(type(self.data["schema_version"]), int)
        self.assertEqual(self.data["schema_version"], 1)
        scenarios = self.data["scenarios"]
        self.assertIsInstance(scenarios, list)
        ids = [scenario["id"] for scenario in scenarios]
        self.assertEqual(len(ids), len(set(ids)), "scenario IDs must be unique")
        self.assertEqual(set(ids), CATEGORIES)
        for scenario in scenarios:
            with self.subTest(scenario=scenario["id"]):
                self.assertEqual(set(scenario), {"id", "description", "init", "steps"})
                self.identifier(scenario["description"])
                self.assertEqual(scenario["init"], {
                    "boot_epoch": "ep-1", "armed": False, "strict_fencing": True,
                    "dedup_ttl_ms": 10000, "exec_timeout_ms": 2000,
                })
                self.assertIs(type(scenario["init"]["armed"]), bool)
                self.assertIs(type(scenario["init"]["strict_fencing"]), bool)
                self.integer(scenario["init"]["dedup_ttl_ms"], 0)
                self.integer(scenario["init"]["exec_timeout_ms"], 1)
                self.assertIsInstance(scenario["steps"], list)
                self.assertTrue(scenario["steps"])

    def test_operations_fields_and_literal_references(self):
        used_ops = set()
        for scenario in self.data["scenarios"]:
            previous_ms = 0
            action_ids = set()
            for index, step in enumerate(scenario["steps"]):
                with self.subTest(scenario=scenario["id"], step=index):
                    self.assertEqual(set(step), {"op", "now_ms", "args", "expect"})
                    op, args, expected = step["op"], step["args"], step["expect"]
                    self.assertIn(op, OP_FIELDS)
                    used_ops.add(op)
                    self.integer(step["now_ms"], previous_ms)
                    previous_ms = step["now_ms"]
                    self.assertIsInstance(args, dict)
                    required = OP_FIELDS[op]
                    self.assertTrue(required <= set(args))
                    allowed = required | (AUTO_FIELDS if op == "submit" else set())
                    self.assertTrue(set(args) <= allowed)
                    if op == "submit":
                        self.assertIn(args["source"], {"auto", "manual"})
                        if args["source"] == "auto":
                            self.assertTrue({"ttl_ms", "capture_age_ms", "utterance_id"} <= set(args))
                            missing = FENCE_FIELDS - set(args)
                            if missing:
                                self.assertEqual(expected["reason"], "missing_fence_fields")
                        action_ids.add(expected["action_id"])
                    elif op in {"mark_executing", "report_result", "get_receipt"}:
                        self.assertIn(args["action_id"], action_ids)
                    if "target" in args:
                        self.assertIn(args["target"], TARGETS)
                    for key in {"ttl_ms", "capture_age_ms", "suppress_ms",
                                "expected_generation"} & set(args):
                        self.integer(args[key])
                    for key in {"action_id", "request_id", "action_kind", "boot_epoch",
                                "recognition_session_id", "reporter_session_id",
                                "fence_id", "utterance_id"} & set(args):
                        self.identifier(args[key])
                    if op == "report_result":
                        self.assertIn(args["outcome"], {"completed", "failed", "unknown"})
                        self.assertIsInstance(args["reason"], str)
                    if op == "issue_fence":
                        self.integer(args["ttl_ms"], 1)
                        self.assertEqual(expected["fence"], {
                            "boot_epoch": scenario["init"]["boot_epoch"],
                            "recognition_session_id": expected["recognition_session_id"],
                            "fence_id": args["fence_id"],
                            "target_generations": expected["generation"],
                            "issued_at_ms": step["now_ms"],
                            "expires_at_ms": step["now_ms"] + args["ttl_ms"],
                        })
        self.assertEqual(used_ops, set(OP_FIELDS), "every declared operation needs a vector")

    def test_exact_expectation_shapes(self):
        for scenario in self.data["scenarios"]:
            for index, step in enumerate(scenario["steps"]):
                with self.subTest(scenario=scenario["id"], step=index):
                    expected = step["expect"]
                    self.assertTrue(EXPECT_REQUIRED <= set(expected))
                    self.assertTrue(set(expected) <= EXPECT_REQUIRED | EXPECT_OPTIONAL)
                    self.assertIn(expected["status"], STATUSES)
                    self.assertIsInstance(expected["reason"], str)
                    self.assertIs(type(expected["armed"]), bool)
                    if expected["recognition_session_id"] is not None:
                        self.identifier(expected["recognition_session_id"])
                    self.target_map(expected["generation"], int)
                    if "receipt_generation" in expected:
                        self.integer(expected["receipt_generation"], 0)
                    if "locked" in expected:
                        self.target_map(expected["locked"], bool)
                    if "receipts" in expected:
                        self.assertIsInstance(expected["receipts"], dict)
                        for receipt in expected["receipts"].values():
                            self.assertEqual(set(receipt), {"status", "reason"})
                            self.assertIn(receipt["status"], STATUSES - {"ok"})
                            self.assertIsInstance(receipt["reason"], str)
                    if step["op"] == "snapshot" and "observed_state" in expected:
                        self.assertEqual(set(expected["observed_state"]), TARGETS)

    def test_reason_and_boundary_coverage(self):
        reasons = {step["expect"]["reason"] for scenario in self.data["scenarios"]
                   for step in scenario["steps"]}
        self.assertTrue({
            "disarmed", "target_locked", "manual_suppressed", "missing_fence_fields",
            "stale_boot_epoch", "stale_recognition_session", "unknown_fence",
            "fence_expired", "stale_generation", "invalid_generation", "expired",
            "duplicate_utterance_action", "request_id_conflict", "forbidden_reporter",
            "execution_timeout", "invalid_action_state",
        } <= reasons)
        for reason in {"disarmed", "target_locked", "manual_suppressed",
                       "stale_recognition_session", "fence_expired",
                       "stale_generation", "expired"}:
            self.assertIn(reason + "_before_execute", reasons)

    def test_portable_json_value_subset(self):
        def check(value):
            self.assertIn(type(value), {dict, list, str, int, bool, type(None)})
            if type(value) is int:
                self.integer(value)
            elif isinstance(value, dict):
                for key, child in value.items():
                    self.assertIsInstance(key, str)
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(self.data)

    def test_protocol_exists_and_defines_all_four_roles(self):
        path = CONTRACTS / "PROTOCOL_V1.md"
        self.assertTrue(path.is_file())
        protocol = path.read_text(encoding="utf-8")
        roles = re.findall(r"^\| `(operator|supervisor|recognition|bridge)` \|", protocol, re.M)
        self.assertCountEqual(roles, ["operator", "supervisor", "recognition", "bridge"])


if __name__ == "__main__":
    unittest.main()
