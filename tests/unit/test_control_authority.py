"""Offline control arbitration contracts, using no sleeps or hardware."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
import json
import threading
import unittest
from uuid import UUID

from app.control import (
    ActionProposal, ActionReceipt, ActionSource, ActionStatus,
    ControlAuthority, ControlTarget, TargetState,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ControlAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.authority = ControlAuthority(armed=True, boot_epoch="boot", clock=self.clock)
        self.proposal = ActionProposal(ControlTarget.PROGRAM, "select", {"source": "a"})

    def submit(self, **changes):
        return self.authority.submit(replace(self.proposal, **changes))

    def assertRejected(self, reason, **changes):
        receipt = self.submit(**changes)
        self.assertEqual(receipt.status, ActionStatus.REJECTED)
        self.assertEqual(receipt.reason, reason)
        return receipt

    def test_default_disarmed_and_manual_bypasses_all_auto_gates(self):
        authority = ControlAuthority(clock=self.clock)
        self.assertFalse(authority.armed)
        self.assertEqual(authority.submit(self.proposal).reason, "disarmed")
        authority.manual_lock(ControlTarget.PROGRAM)
        authority.manual_override(ControlTarget.PROGRAM, suppress_s=10)
        manual = replace(self.proposal, source=ActionSource.MANUAL, boot_epoch="old",
                         expected_generation=-1, ttl_ms=0, issued_monotonic=0)
        receipt = authority.submit(manual)
        self.assertEqual(receipt.status, ActionStatus.ACCEPTED)
        self.assertEqual(receipt.generation, 3)
        self.assertEqual(authority.mark_executing(receipt.action_id).status, ActionStatus.EXECUTING)
        self.assertTrue(authority.arm("ready")["armed"])
        self.assertEqual({s['generation'] for s in authority.snapshot()['targets'].values()},
                         {1, 4})  # presentation/layout/IR=1, program=4
        self.assertFalse(authority.disarm("stop")["armed"])
        self.assertEqual(authority.target_state(ControlTarget.PROGRAM).generation, 5)
        self.assertEqual(authority.target_state(ControlTarget.IR).generation, 2)

    def test_identifiers_defaults_and_frozen_proposals(self):
        other = ControlAuthority(clock=self.clock)
        self.assertNotEqual(other.boot_epoch, ControlAuthority().boot_epoch)
        UUID(hex=other.boot_epoch, version=4)
        first, second = self.submit(), self.submit()
        for receipt in (first, second):
            UUID(hex=receipt.action_id, version=4)
            UUID(hex=receipt.request_id, version=4)
            self.assertEqual(receipt.boot_epoch, "boot")
        self.assertNotEqual(first.action_id, second.action_id)
        self.assertEqual(self.proposal.action_id, "")
        with self.assertRaises(FrozenInstanceError):
            self.proposal.action_id = "changed"
        explicit = self.submit(action_id="action", request_id="request")
        self.assertEqual((explicit.action_id, explicit.request_id), ("action", "request"))
        with self.assertRaises(ValueError):
            self.submit(action_id="action")
        self.assertEqual(self.authority.get_receipt("action"), explicit)
        self.assertIsNot(self.proposal.payload, ActionProposal(ControlTarget.IR, "send", None).payload)

    def test_independent_targets_and_lock_ownership(self):
        state = self.authority.manual_lock(ControlTarget.PRESENTATION, actor="director")
        self.assertEqual((state.generation, state.locked, state.locked_by), (1, True, "director"))
        self.assertRejected("target_locked", target=ControlTarget.PRESENTATION)
        for target in (ControlTarget.PROGRAM, ControlTarget.IR, ControlTarget.LAYOUT):
            receipt = self.submit(target=target)
            self.assertEqual(receipt.status, ActionStatus.ACCEPTED)
            self.assertEqual(receipt.generation, 0)
        self.authority.manual_override(ControlTarget.IR)
        self.assertEqual(self.authority.target_state(ControlTarget.IR).generation, 1)
        self.assertEqual(self.authority.target_state(ControlTarget.PROGRAM).generation, 0)

    def test_suppression_deadline_extension_and_resume(self):
        target = ControlTarget.PROGRAM
        state = self.authority.manual_override(target, suppress_s=5)
        self.assertFalse(state.locked)
        self.assertTrue(state.suppressed)
        self.clock.advance(1)
        state = self.authority.manual_override(target, suppress_s=1)
        self.assertEqual(state.suppress_until, 105)
        self.assertRejected("manual_suppressed")
        self.clock.advance(4)
        self.assertFalse(self.authority.target_state(target).suppressed)
        self.assertEqual(self.submit().status, ActionStatus.ACCEPTED)
        self.authority.manual_override(target, suppress_s=20)
        self.authority.manual_lock(target)
        self.clock.advance(100)
        self.assertRejected("target_locked")
        generation = self.authority.target_state(target).generation
        state = self.authority.resume_auto(target)
        self.assertEqual(state.generation, generation)
        self.assertEqual((state.locked, state.locked_by, state.suppress_until), (False, None, 0))
        self.assertEqual(self.submit().status, ActionStatus.ACCEPTED)
        self.authority.manual_override(target, suppress_s=50)
        self.assertFalse(self.authority.resume_auto(target).suppressed)

    def test_epoch_and_generations(self):
        self.assertRejected("stale_boot_epoch", boot_epoch="old")
        self.authority.manual_override(ControlTarget.PROGRAM)
        self.assertRejected("stale_generation", expected_generation=0)
        self.assertRejected("invalid_generation", expected_generation=2)
        for epoch in (None, "boot"):
            self.assertEqual(self.submit(boot_epoch=epoch, expected_generation=1).status,
                             ActionStatus.ACCEPTED)
        self.assertEqual(self.submit().generation, 1)

    def test_ttl_uses_injected_clock_and_strict_boundary(self):
        for ttl in (0, -1):
            self.assertRejected("expired", ttl_ms=ttl)
        issued = self.clock()
        self.clock.advance(3)
        self.assertEqual(self.submit(issued_monotonic=issued).status, ActionStatus.ACCEPTED)
        self.clock.advance(0.001)
        self.assertRejected("expired", issued_monotonic=issued)
        self.assertEqual(self.submit().status, ActionStatus.ACCEPTED)
        self.assertRejected("expired", issued_monotonic=0)

    def test_rejection_precedence(self):
        self.authority.disarm()
        self.authority.manual_lock(ControlTarget.PROGRAM)
        self.authority.manual_override(ControlTarget.PROGRAM, suppress_s=10)
        changes = dict(boot_epoch="old", expected_generation=-1, ttl_ms=0)
        self.assertRejected("disarmed", **changes)
        self.authority.arm()
        self.assertRejected("target_locked", **changes)
        self.authority.resume_auto(ControlTarget.PROGRAM)
        self.authority.manual_override(ControlTarget.PROGRAM, suppress_s=10)
        self.assertRejected("manual_suppressed", **changes)
        self.clock.advance(10)
        self.assertRejected("stale_boot_epoch", **changes)
        changes["boot_epoch"] = "boot"
        self.assertRejected("stale_generation", **changes)
        changes["expected_generation"] = 99
        self.assertRejected("invalid_generation", **changes)
        changes["expected_generation"] = None
        self.assertRejected("expired", **changes)
        self.submit(utterance_id="u")
        self.assertRejected("expired", utterance_id="u", ttl_ms=0)

    def test_dedup_canonicalizes_nested_dicts_across_recognition_paths(self):
        desired = {"a": 1, "nested": {"x": 2, "y": [3, 4]}}
        reversed_desired = {"nested": {"y": [3, 4], "x": 2}, "a": 1}
        self.submit(utterance_id="u", evidence_id="kws", desired_state=desired)
        for path in ("paraformer", "sensevoice"):
            self.assertRejected("duplicate_utterance_action", utterance_id="u",
                                evidence_id=path, desired_state=reversed_desired)
        for changes in ({"utterance_id": "other"}, {"target": ControlTarget.IR},
                        {"action_kind": "different"}, {"desired_state": {"a": 2}}):
            kwargs = dict(utterance_id="u", desired_state=desired)
            kwargs.update(changes)
            self.assertEqual(self.submit(**kwargs).status, ActionStatus.ACCEPTED)
        self.clock.advance(9)
        self.assertRejected("duplicate_utterance_action", utterance_id="u", desired_state=desired)
        self.clock.advance(1)
        self.assertEqual(self.submit(utterance_id="u", desired_state=desired).status, ActionStatus.ACCEPTED)

    def test_failed_unknown_and_evicted_receipts_keep_dedup(self):
        for terminal in ("mark_failed", "mark_unknown"):
            with self.subTest(terminal=terminal):
                authority = ControlAuthority(armed=True, clock=self.clock, max_receipts=1)
                proposal = replace(self.proposal, utterance_id="u")
                receipt = authority.submit(proposal)
                authority.mark_executing(receipt.action_id)
                getattr(authority, terminal)(receipt.action_id, reason="no confirmation")
                authority.submit(self.proposal)
                self.assertIsNone(authority.get_receipt(receipt.action_id))
                self.assertEqual(authority.submit(proposal).reason, "duplicate_utterance_action")

    def test_rejected_and_manual_proposals_do_not_reserve_dedup(self):
        self.authority.disarm()
        self.assertRejected("disarmed", utterance_id="u")
        self.authority.arm()
        self.submit(utterance_id="u", source=ActionSource.MANUAL)
        self.assertEqual(self.submit(utterance_id="u").status, ActionStatus.ACCEPTED)
        self.assertEqual(self.submit(utterance_id="u", source=ActionSource.MANUAL).status,
                         ActionStatus.ACCEPTED)

    def test_execution_rechecks_manual_races(self):
        cases = [
            (lambda a: a.disarm(), "disarmed_before_execute"),
            (lambda a: a.manual_lock(ControlTarget.PROGRAM), "target_locked_before_execute"),
            (lambda a: a.manual_override(ControlTarget.PROGRAM, suppress_s=10),
             "manual_suppressed_before_execute"),
            (lambda a: a.manual_override(ControlTarget.PROGRAM), "stale_generation_before_execute"),
            (lambda a: a.submit(replace(self.proposal, source=ActionSource.MANUAL)),
             "stale_generation_before_execute"),
        ]
        for intervene, reason in cases:
            with self.subTest(reason=reason):
                authority = ControlAuthority(armed=True, clock=self.clock)
                accepted = authority.submit(self.proposal)
                intervene(authority)
                receipt = authority.mark_executing(accepted.action_id)
                self.assertEqual((receipt.status, receipt.reason), (ActionStatus.REJECTED, reason))
                with self.assertRaises(ValueError):
                    authority.mark_executing(receipt.action_id)

    def test_other_target_intervention_does_not_invalidate_execution(self):
        receipt = self.submit()
        self.authority.manual_lock(ControlTarget.PRESENTATION)
        self.assertEqual(self.authority.mark_executing(receipt.action_id).status, ActionStatus.EXECUTING)

    def test_execution_rechecks_queued_ttl_with_strict_boundary_and_manual_exemption(self):
        for elapsed, expected in ((3.001, ActionStatus.REJECTED),
                                  (3.0, ActionStatus.EXECUTING)):
            with self.subTest(elapsed=elapsed):
                issued = self.clock()
                receipt = self.submit(issued_monotonic=issued)
                self.clock.advance(elapsed)
                result = self.authority.mark_executing(receipt.action_id)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.reason,
                                 "expired_before_execute" if expected == ActionStatus.REJECTED else "")
        # Missing issued_monotonic uses the submission time for the deadline.
        receipt = self.submit(ttl_ms=1000)
        self.clock.advance(2)
        self.assertEqual(self.authority.mark_executing(receipt.action_id).reason,
                         "expired_before_execute")
        manual = self.submit(source=ActionSource.MANUAL, issued_monotonic=0, ttl_ms=0)
        self.clock.advance(100)
        self.assertEqual(self.authority.mark_executing(manual.action_id).status,
                         ActionStatus.EXECUTING)

    def test_strict_transition_matrix_and_timestamps(self):
        finishes = {"mark_completed": ActionStatus.COMPLETED,
                    "mark_failed": ActionStatus.FAILED, "mark_unknown": ActionStatus.UNKNOWN}
        for finish, status in finishes.items():
            receipt = self.submit()
            for method in finishes:
                with self.assertRaises(ValueError):
                    getattr(self.authority, method)(receipt.action_id)
            self.clock.advance(1)
            executing = self.authority.mark_executing(receipt.action_id)
            self.assertEqual(executing.status, ActionStatus.EXECUTING)
            self.assertEqual(executing.created_monotonic, receipt.created_monotonic)
            self.assertEqual(executing.updated_monotonic, self.clock())
            with self.assertRaises(ValueError):
                self.authority.mark_executing(receipt.action_id)
            self.clock.advance(1)
            result = getattr(self.authority, finish)(receipt.action_id, reason="result")
            self.assertEqual((result.status, result.reason), (status, "result"))
            self.assertEqual(result.updated_monotonic, self.clock())
            for method in ("mark_executing", *finishes):
                with self.assertRaises(ValueError):
                    getattr(self.authority, method)(receipt.action_id)
        rejected = self.assertRejected("expired", ttl_ms=0)
        for method in ("mark_executing", *finishes):
            with self.assertRaises(ValueError):
                getattr(self.authority, method)(rejected.action_id)
            with self.assertRaises(KeyError):
                getattr(self.authority, method)("missing")

    def test_observed_state_is_independent_and_defensively_copied(self):
        receipt = self.submit()
        observed = {"page": {"number": 4}}
        state = self.authority.update_observed_state(ControlTarget.PROGRAM, observed)
        observed["page"]["number"] = 99
        state.observed_state["page"]["number"] = 100
        self.assertEqual(self.authority.target_state(ControlTarget.PROGRAM).observed_state,
                         {"page": {"number": 4}})
        self.assertEqual(self.authority.get_receipt(receipt.action_id).status, ActionStatus.ACCEPTED)
        self.assertIsNone(self.authority.get_receipt(receipt.action_id).observed_state)
        self.authority.mark_executing(receipt.action_id)
        result = self.authority.mark_completed(receipt.action_id, observed_state={"page": 5})
        self.authority.update_observed_state(ControlTarget.PROGRAM, {"page": 6})
        self.assertEqual(self.authority.get_receipt(receipt.action_id).observed_state, {"page": 5})
        result.observed_state["page"] = 999
        result.status = ActionStatus.FAILED
        self.assertEqual(self.authority.get_receipt(receipt.action_id).status, ActionStatus.COMPLETED)
        data = self.authority.snapshot()
        json.dumps(data)
        data["targets"]["program"]["observed_state"]["page"] = 999
        data["receipts"][0]["observed_state"]["page"] = 999
        self.assertEqual(self.authority.target_state(ControlTarget.PROGRAM).observed_state, {"page": 6})
        self.assertEqual(self.authority.get_receipt(receipt.action_id).observed_state, {"page": 5})
        self.assertIsInstance(result, ActionReceipt)
        self.assertIsInstance(state, TargetState)
        self.assertEqual(result.to_dict()["status"], "failed")
        self.assertEqual(state.to_dict()["target"], "program")

    def test_completion_without_observation_preserves_target_state(self):
        self.authority.update_observed_state(ControlTarget.PROGRAM, {"page": 2})
        for finish in ("mark_completed", "mark_failed", "mark_unknown"):
            receipt = self.submit()
            self.authority.mark_executing(receipt.action_id)
            result = getattr(self.authority, finish)(receipt.action_id)
            self.assertIsNone(result.observed_state)
            self.assertEqual(self.authority.target_state(ControlTarget.PROGRAM).observed_state, {"page": 2})
        receipt = self.submit()
        self.authority.mark_executing(receipt.action_id)
        self.authority.mark_completed(receipt.action_id, observed_state={})
        self.assertEqual(self.authority.target_state(ControlTarget.PROGRAM).observed_state, {})

    def test_fifo_eviction_is_not_affected_by_reads_or_transitions(self):
        authority = ControlAuthority(armed=True, max_receipts=2, clock=self.clock)
        first, second = authority.submit(self.proposal), authority.submit(self.proposal)
        authority.get_receipt(first.action_id)
        authority.mark_executing(first.action_id)
        third = authority.submit(self.proposal)
        self.assertIsNone(authority.get_receipt(first.action_id))
        self.assertEqual([r["action_id"] for r in authority.snapshot()["receipts"]],
                         [second.action_id, third.action_id])
        with self.assertRaises(KeyError):
            authority.mark_completed(first.action_id)
        for kwargs in ({"max_receipts": 0}, {"max_receipts": -1}, {"dedup_ttl_s": -1}):
            with self.assertRaises(ValueError):
                ControlAuthority(**kwargs)

    def test_concurrent_manual_generations_and_receipt_bound(self):
        authority = ControlAuthority(max_receipts=32, clock=self.clock)
        barrier = threading.Barrier(8)

        def worker(_):
            barrier.wait(timeout=10)
            generations = []
            for _ in range(25):
                receipt = authority.submit(replace(self.proposal, source=ActionSource.MANUAL))
                generations.append(receipt.generation)
                authority.snapshot()
                authority.target_state(ControlTarget.PROGRAM)
            return generations

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(8)))
        self.assertEqual(sorted(g for result in results for g in result), list(range(1, 201)))
        self.assertEqual(authority.target_state(ControlTarget.PROGRAM).generation, 200)
        self.assertEqual(len(authority.snapshot()["receipts"]), 32)

    def test_concurrent_duplicate_submission_has_exactly_one_winner(self):
        barrier = threading.Barrier(8)

        def worker(_):
            barrier.wait(timeout=10)
            return self.submit(utterance_id="shared")

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(worker, range(8)))
        self.assertEqual(sum(r.status == ActionStatus.ACCEPTED for r in receipts), 1)
        self.assertEqual(sum(r.reason == "duplicate_utterance_action" for r in receipts), 7)


if __name__ == "__main__":
    unittest.main()
