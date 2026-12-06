"""Execute the shared v1 vectors and automatic IR safety regressions offline."""

import ast
from dataclasses import replace
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.control import (
    ActionProposal, ActionReceipt, ActionSource, ActionStatus, ControlAuthority,
    ControlTarget, FenceRecord,
)


ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "docs/contracts/control_authority_vectors.json").read_text(
    encoding="utf-8"))


class MillisecondClock:
    now_ms = 0

    def __call__(self):
        return self.now_ms / 1000


class VectorRunner:
    """Only adapts API shapes; no duplicated arbitration logic or expected defaults."""

    def __init__(self, init):
        self.clock = MillisecondClock()
        self.authority = ControlAuthority(clock=self.clock, **init)

    def step(self, step):
        self.clock.now_ms = step["now_ms"]
        op, args = step["op"], dict(step["args"])
        if "target" in args:
            args["target"] = ControlTarget(args["target"])
        result = None
        status, reason = "ok", ""
        try:
            if op == "submit":
                args["source"] = ActionSource(args["source"])
                result = self.authority.submit(ActionProposal(**args))
            elif op in {
                "arm", "disarm", "rotate_recognition_session", "issue_fence",
                "manual_lock", "manual_override", "resume_auto", "mark_executing",
                "report_result", "expire_inflight", "update_observed_state",
                "get_receipt", "snapshot",
            }:
                result = getattr(self.authority, op)(**args)
            else:
                raise AssertionError("unimplemented vector operation: " + op)
        except (ValueError, KeyError) as error:
            status, reason = "rejected", error.args[0]
        if isinstance(result, ActionReceipt):
            status, reason = result.status.value, result.reason
        snapshot = self.authority.snapshot()
        actual = {
            "status": status, "reason": reason,
            "generation": {t: s["generation"] for t, s in snapshot["targets"].items()},
            "armed": snapshot["armed"],
            "recognition_session_id": snapshot["recognition_session_id"],
            "locked": {t: s["locked"] for t, s in snapshot["targets"].items()},
            "receipts": {r["action_id"]: {"status": r["status"], "reason": r["reason"]}
                         for r in snapshot["receipts"]},
        }
        if isinstance(result, ActionReceipt):
            actual.update(action_id=result.action_id, receipt_generation=result.generation,
                          observed_state=result.observed_state)
        elif isinstance(result, FenceRecord):
            actual["fence"] = result.to_dict()
        elif op == "snapshot":
            actual["observed_state"] = {t: s["observed_state"]
                                        for t, s in snapshot["targets"].items()}
        elif op == "update_observed_state" and result is not None:
            actual["observed_state"] = result.observed_state
        return actual


class SharedVectorTests(unittest.TestCase):
    def test_suite_has_all_12_scenarios_and_148_steps(self):
        self.assertEqual(VECTORS["schema_version"], 1)
        self.assertEqual(len(VECTORS["scenarios"]), 12)
        self.assertEqual(len({s["id"] for s in VECTORS["scenarios"]}), 12)
        self.assertEqual(sum(len(s["steps"]) for s in VECTORS["scenarios"]), 148)


def vector_test(scenario):
    def run(self):
        runner = VectorRunner(scenario["init"])
        # Fail at the first broken step so later assertions cannot obscure it.
        for index, step in enumerate(scenario["steps"]):
            actual = runner.step(step)
            for field, expected in step["expect"].items():
                self.assertIn(field, actual, (scenario["id"], index, step["op"], field))
                self.assertEqual(actual[field], expected,
                                 (scenario["id"], index, step["op"], field))
    return run


for _scenario in VECTORS["scenarios"]:
    setattr(SharedVectorTests, "test_" + _scenario["id"], vector_test(_scenario))


def ir_method():
    """Load the real method without importing ListenManager's ML dependencies."""
    tree = ast.parse((ROOT / "app/managers/listen_manager.py").read_text(encoding="utf-8"))
    node = next(n for cls in tree.body if isinstance(cls, ast.ClassDef)
                for n in cls.body if isinstance(n, ast.FunctionDef)
                and n.name == "_fire_ir_for_prompt")
    scope = {"time": time, "IR_DEBOUNCE_S": 1.0}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<listen-ir>", "exec"), scope)
    return scope["_fire_ir_for_prompt"]


class AutomaticIRTests(unittest.TestCase):
    def setUp(self):
        self.fire = ir_method()
        self.authority = ControlAuthority()
        self.serial = Mock()
        self.serial.get_status.return_value = {"is_bound": True}
        self.serial.send_hex.return_value = (True, "sent")
        self.listener = SimpleNamespace(
            _ir_manager=Mock(), _serial_manager=self.serial,
            _ir_last_fire={}, _process_lock=threading.Lock(),
            _control_authority=self.authority, log=Mock(), add_emit_log=Mock())
        self.listener._ir_manager.get_codes.return_value = {"lights": "AA BB"}

    def send(self):
        return self.fire(self.listener, "speaker", "lights")

    def last_receipt(self):
        receipts = self.authority.snapshot()["receipts"]
        self.assertTrue(receipts)
        return receipts[-1]

    def test_disarm_blocks_and_rearm_does_not_inherit_rejected_debounce(self):
        self.assertEqual(self.send()["error"], "disarmed")
        self.serial.send_hex.assert_not_called()
        self.assertEqual(self.last_receipt()["target"], "ir")
        self.authority.arm()
        self.assertTrue(self.send()["success"])
        self.serial.send_hex.assert_called_once_with("AA BB")
        self.assertEqual(self.last_receipt()["status"], "completed")
        self.assertEqual(self.last_receipt()["action_kind"], "send_ir")

    def test_manual_ir_lock_blocks_but_other_target_lock_does_not(self):
        self.authority.arm()
        self.authority.manual_lock(ControlTarget.IR)
        self.assertEqual(self.send()["error"], "target_locked")
        self.serial.send_hex.assert_not_called()
        self.authority.resume_auto(ControlTarget.IR)
        self.authority.manual_lock(ControlTarget.PRESENTATION)
        self.assertTrue(self.send()["success"])

    def test_execution_rechecks_disarm_and_target_lock_races(self):
        for gate, reason in ((lambda: self.authority.disarm(), "disarmed_before_execute"),
                             (lambda: self.authority.manual_lock(ControlTarget.IR),
                              "target_locked_before_execute")):
            with self.subTest(reason=reason):
                self.authority.resume_auto(ControlTarget.IR)
                self.authority.arm()
                mark = self.authority.mark_executing
                def intervene(action_id):
                    gate()
                    return mark(action_id)
                with patch.object(self.authority, "mark_executing", side_effect=intervene):
                    self.assertEqual(self.send()["error"], reason)
                self.serial.send_hex.assert_not_called()

    def test_result_classification_and_no_retry_of_uncertain_delivery(self):
        for reply, status in (((False, "invalid hex"), "failed"),
                              ((False, "Incomplete serial write; delivery unknown"), "unknown"),
                              ((False, "partial write"), "unknown"),
                              ((False, "Write timed out"), "unknown"),
                              ((False, "timeout"), "unknown"),
                              (OSError("device removed"), "unknown")):
            with self.subTest(reply=str(reply)):
                self.listener._ir_last_fire.clear()
                self.authority.arm()
                self.serial.send_hex.reset_mock()
                if isinstance(reply, Exception):
                    self.serial.send_hex.side_effect = reply
                else:
                    self.serial.send_hex.side_effect = None
                    self.serial.send_hex.return_value = reply
                self.assertFalse(self.send()["success"])
                self.assertEqual(self.last_receipt()["status"], status)
                self.assertTrue(self.send()["debounced"])
                self.serial.send_hex.assert_called_once()

    def test_ir_commit_survives_disarm_inside_send(self):
        self.authority.arm()
        def committed_send(_):
            self.assertEqual(self.last_receipt()["status"], "executing")
            self.authority.disarm()
            return True, "sent"
        self.serial.send_hex.side_effect = committed_send
        self.assertTrue(self.send()["success"])
        self.assertEqual(self.last_receipt()["status"], "completed")
        self.assertFalse(self.authority.armed)

    def test_router_authority_is_used_when_direct_attribute_is_absent(self):
        del self.listener._control_authority
        self.listener._presentation_router = SimpleNamespace(authority=self.authority)
        self.assertEqual(self.send()["error"], "disarmed")
        self.serial.send_hex.assert_not_called()

    def test_no_authority_keeps_legacy_behavior(self):
        del self.listener._control_authority
        self.assertTrue(self.send()["success"])
        self.serial.send_hex.assert_called_once_with("AA BB")

    def test_strict_ir_uses_registered_fence_and_fails_closed_without_session(self):
        self.authority = ControlAuthority(strict_fencing=True)
        self.listener._control_authority = self.authority
        self.authority.arm()
        self.assertEqual(self.send()["error"], "ir_authorization_failed")
        self.serial.send_hex.assert_not_called()
        self.authority.rotate_recognition_session()
        self.authority.arm()
        self.assertTrue(self.send()["success"])
        self.assertEqual(self.last_receipt()["recognition_session_id"],
                         self.authority.recognition_session_id)


class StrictAuthorityEdgeTests(unittest.TestCase):
    def setUp(self):
        self.clock = MillisecondClock()
        self.authority = ControlAuthority(strict_fencing=True, clock=self.clock, max_receipts=1)
        self.authority.rotate_recognition_session()
        self.authority.arm()
        self.fence = self.authority.issue_fence(5000)
        self.proposal = ActionProposal(
            ControlTarget.IR, "send_ir", {"ir_code": "AA"}, request_id="request-1",
            utterance_id="utterance-1", boot_epoch=self.fence.boot_epoch,
            recognition_session_id=self.fence.recognition_session_id,
            fence_id=self.fence.fence_id, expected_generation=self.fence.target_generations["ir"],
            ttl_ms=100, capture_age_ms=0)

    def test_old_fence_cannot_be_refreshed_by_editing_generation(self):
        self.authority.disarm()
        self.authority.arm()
        proposal = replace(self.proposal,
                           expected_generation=self.authority.target_state(ControlTarget.IR).generation)
        self.assertEqual(self.authority.submit(proposal).reason, "stale_generation")

    def test_explicit_request_replay_survives_recent_receipt_eviction(self):
        receipt = self.authority.submit(self.proposal)
        self.authority.mark_executing(receipt.action_id)
        self.authority.mark_completed(receipt.action_id)
        self.authority.submit(replace(self.proposal, request_id="request-2", utterance_id="utterance-2"))
        self.assertEqual(len(self.authority.snapshot()["receipts"]), 1)
        replay = self.authority.submit(self.proposal)
        self.assertEqual((replay.action_id, replay.status), (receipt.action_id, ActionStatus.COMPLETED))
        self.assertEqual(self.authority.get_receipt_by_request_id("request-1"), replay)

    def test_late_result_expires_without_explicit_sweep(self):
        receipt = self.authority.submit(self.proposal)
        self.authority.mark_executing(receipt.action_id)
        self.clock.now_ms = 2001
        with self.assertRaisesRegex(ValueError, "invalid_action_state"):
            self.authority.report_result(receipt.action_id, self.fence.recognition_session_id,
                                         "completed")
        receipt = self.authority.get_receipt(receipt.action_id)
        self.assertEqual((receipt.status, receipt.reason),
                         (ActionStatus.UNKNOWN, "execution_timeout"))

    def test_fence_and_proposal_state_are_detached(self):
        self.fence.target_generations["ir"] = 999
        receipt = self.authority.submit(self.proposal)
        self.proposal.desired_state["ir_code"] = "BB"
        self.assertEqual(self.authority.mark_executing(receipt.action_id).status,
                         ActionStatus.EXECUTING)

    def test_strict_malformed_proposals_are_schema_errors(self):
        for changes in ({"ttl_ms": None}, {"capture_age_ms": None},
                        {"capture_age_ms": True}, {"expected_generation": -1},
                        {"desired_state": {"float": 1.5}}, {"request_id": ""}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, "invalid_proposal"):
                    self.authority.submit(replace(self.proposal, **changes))


if __name__ == "__main__":
    unittest.main()
