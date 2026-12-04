"""Deterministic, offline contracts for fresh-voiceprint speaker tracking."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
import json
import threading
import unittest
from uuid import UUID

from app.control import (
    EvidenceSource, IdentityEvidence, SpeakerDecision, SpeakerStatus, SpeakerTracker,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class SpeakerTrackerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tracker = SpeakerTracker(clock=self.clock)
        self.evidence = IdentityEvidence("audio", 10.0, 10.25, "alice", 0.8, 0.3)

    def hit(self, **changes):
        return self.tracker.ingest(replace(self.evidence, **changes))

    def confirm(self, user="alice"):
        self.hit(candidate_user=user)
        result = self.hit(candidate_user=user)
        self.assertTrue(result.switched)
        self.assertEqual(result.current_speaker, user)
        return result

    def test_initial_confirmation_requires_both_hits_and_duration(self):
        self.tracker = SpeakerTracker(confirm_hits=2, confirm_duration_s=1, clock=self.clock)
        for hits in (1, 2, 3):
            result = self.hit()
            self.assertEqual(result.status, SpeakerStatus.CANDIDATE)
            self.assertFalse(result.switched)
            self.assertIsNone(result.current_speaker)
            self.assertEqual(result.candidate_speaker, "alice")
            self.assertEqual(result.consecutive_hits, hits)
            self.assertEqual(result.accumulated_duration_s, hits * 0.25)
        result = self.hit()
        self.assertEqual(result.reason, "confirmed_initial")
        self.assertTrue(result.accepted_for_tracking)
        self.assertTrue(result.switched)
        self.assertIsNone(result.previous_speaker)
        self.assertIsNone(result.candidate_speaker)
        self.assertEqual((result.consecutive_hits, result.accumulated_duration_s), (0, 0))
        self.assertEqual(result.observed_at, self.clock())

    def test_duration_alone_does_not_replace_hit_requirement(self):
        self.tracker = SpeakerTracker(confirm_hits=3, confirm_duration_s=1, clock=self.clock)
        self.assertEqual(self.hit(ended_at=12).status, SpeakerStatus.CANDIDATE)
        self.assertEqual(self.hit().status, SpeakerStatus.CANDIDATE)
        self.assertEqual(self.hit().status, SpeakerStatus.CONFIRMED)

    def test_candidate_changes_reset_hits_and_duration(self):
        self.hit()
        result = self.hit(candidate_user="bob", ended_at=10.5)
        self.assertEqual((result.candidate_speaker, result.consecutive_hits,
                          result.accumulated_duration_s), ("bob", 1, 0.5))
        result = self.hit()
        self.assertEqual((result.candidate_speaker, result.consecutive_hits), ("alice", 1))

    def test_non_voiceprint_sources_never_confirm_maintain_or_switch(self):
        for source in EvidenceSource:
            if source == EvidenceSource.VOICEPRINT:
                continue
            with self.subTest(source=source):
                self.tracker.reset()
                for _ in range(3):
                    result = self.hit(source=source, top1_score=0.99, margin=0.9)
                    self.assertFalse(result.accepted_for_tracking)
                    self.assertEqual(result.reason, "non_voiceprint_source_rejected")
                    self.assertEqual(result.status, SpeakerStatus.UNKNOWN)
                self.confirm()
                self.clock.advance(3)
                for user in ("alice", "bob"):
                    result = self.hit(source=source, candidate_user=user, top1_score=0.99, margin=0.9)
                    self.assertEqual(result.current_speaker, "alice")
                    self.assertFalse(result.switched)
                self.clock.advance(12.001)
                result = self.hit(source=source)
                self.assertEqual(result.status, SpeakerStatus.UNKNOWN)
                self.assertIsNone(result.current_speaker)

    def test_source_guard_preserves_initial_and_challenger_accumulators(self):
        for confirmed in (False, True):
            self.tracker.reset()
            if confirmed:
                self.confirm()
                self.clock.advance(3)
            user = "bob" if confirmed else "alice"
            self.hit(candidate_user=user)
            before = self.tracker.snapshot()
            for source in (EvidenceSource.TEXT_RESCUE, EvidenceSource.SESSION_SMOOTH,
                           EvidenceSource.LEGACY_CACHE, EvidenceSource.UNKNOWN):
                self.hit(source=source, candidate_user="other", top1_score=0.99, margin=0.9)
                self.assertEqual(self.tracker.snapshot(), before)
            self.assertTrue(self.hit(candidate_user=user).switched)

    def test_low_score_margin_and_no_candidate_clear_unstable_streaks(self):
        for kwargs, reason in (({"top1_score": 0.49}, "score_below_threshold"),
                               ({"margin": 0.09}, "margin_below_threshold"),
                               ({"candidate_user": None}, "no_candidate"),
                               ({"candidate_user": "   "}, "no_candidate")):
            with self.subTest(reason=reason, kwargs=kwargs):
                self.tracker.reset()
                self.hit()
                result = self.hit(**kwargs)
                self.assertEqual(result.reason, reason)
                self.assertFalse(result.accepted_for_tracking)
                self.assertEqual(result.status, SpeakerStatus.UNKNOWN)
                self.assertEqual((result.consecutive_hits, result.accumulated_duration_s), (0, 0))
                self.assertIsNone(result.candidate_speaker)
                self.assertFalse(self.hit().switched)

    def test_switch_hysteresis_and_inclusive_thresholds(self):
        self.tracker = SpeakerTracker(accept_threshold=0.5, min_margin=0.1,
                                      switch_threshold=0.6, switch_min_margin=0.2,
                                      confirm_hits=1, hold_s=0, clock=self.clock)
        self.assertTrue(self.hit(top1_score=0.5, margin=0.1).switched)
        result = self.hit(candidate_user="bob", top1_score=0.59, margin=0.3)
        self.assertEqual(result.reason, "score_below_threshold")
        result = self.hit(candidate_user="bob", top1_score=0.6, margin=0.19)
        self.assertEqual(result.reason, "margin_below_threshold")
        self.assertEqual(result.current_speaker, "alice")
        result = self.hit(candidate_user="bob", top1_score=0.6, margin=0.2)
        self.assertEqual(result.reason, "confirmed_switched")
        self.assertEqual(result.previous_speaker, "alice")
        self.assertTrue(result.switched)

    def test_switch_requirements_never_lower_than_initial_requirements(self):
        self.tracker = SpeakerTracker(accept_threshold=0.7, min_margin=0.3,
                                      switch_threshold=0.5, switch_min_margin=0.1,
                                      confirm_hits=1, hold_s=0, clock=self.clock)
        self.hit(margin=0.4)
        self.assertEqual(self.hit(candidate_user="bob", top1_score=0.6, margin=0.4).reason,
                         "score_below_threshold")
        self.assertEqual(self.hit(candidate_user="bob", margin=0.2).reason,
                         "margin_below_threshold")

    def test_hold_window_does_not_accumulate_and_ends_at_exact_boundary(self):
        self.confirm()
        self.assertEqual(self.tracker.snapshot()["hold_remaining_s"], 3)
        for _ in range(3):
            result = self.hit(candidate_user="bob")
            self.assertEqual(result.reason, "hold_window_active")
            self.assertFalse(result.accepted_for_tracking)
            self.assertFalse(result.switched)
            self.assertEqual(result.current_speaker, "alice")
            self.assertEqual(result.candidate_speaker, "bob")
            self.assertEqual((result.consecutive_hits, result.accumulated_duration_s), (0, 0))
        self.clock.advance(3)
        result = self.hit(candidate_user="bob")
        self.assertEqual(result.reason, "candidate_accumulating")
        self.assertEqual(result.status, SpeakerStatus.CONFIRMED)
        self.assertEqual(result.current_speaker, "alice")
        self.assertEqual(result.consecutive_hits, 1)
        result = self.hit(candidate_user="bob")
        self.assertTrue(result.switched)
        self.assertEqual(self.tracker.snapshot()["hold_remaining_s"], 3)

    def test_staleness_snapshot_strict_boundary_and_clears_challenger(self):
        self.confirm()
        self.clock.advance(15)
        self.hit(candidate_user="bob")
        self.assertEqual(self.tracker.snapshot()["current_speaker"], "alice")
        self.clock.advance(0.001)
        self.assertEqual(self.tracker.snapshot(), {
            "status": "unknown", "current_speaker": None, "candidate_speaker": None,
            "consecutive_hits": 0, "accumulated_duration_s": 0.0, "hold_remaining_s": 0.0,
        })

    def test_ingest_decays_before_validation_and_accepts_new_initial_candidate(self):
        for changes in ({"source": EvidenceSource.TEXT_RESCUE}, {"ended_at": 9}):
            self.tracker.reset()
            self.confirm()
            self.clock.advance(16)
            result = self.hit(**changes)
            self.assertEqual(result.status, SpeakerStatus.UNKNOWN)
            self.assertIsNone(result.current_speaker)
        result = self.hit(candidate_user="bob")
        self.assertEqual(result.status, SpeakerStatus.CANDIDATE)
        self.assertEqual(self.hit(candidate_user="bob").reason, "confirmed_initial")

    def test_fresh_same_speaker_refreshes_staleness_and_clears_challenger(self):
        self.confirm()
        self.clock.advance(10)
        self.hit(candidate_user="bob")
        result = self.hit(top1_score=0.50, margin=0.10)
        self.assertEqual(result.reason, "confirmed_maintained")
        self.assertFalse(result.switched)
        self.assertTrue(result.accepted_for_tracking)
        self.assertEqual(result.previous_speaker, "alice")
        self.assertIsNone(result.candidate_speaker)
        self.assertEqual(result.consecutive_hits, 0)
        self.assertEqual(self.tracker.snapshot()["hold_remaining_s"], 0)
        self.clock.advance(15)
        self.assertEqual(self.tracker.snapshot()["current_speaker"], "alice")
        self.clock.advance(0.001)
        self.assertIsNone(self.tracker.snapshot()["current_speaker"])

    def test_multi_speaker_alternation_and_noise_interrupts_challenger(self):
        self.confirm()
        for user in ("bob", "carol", "alice"):
            previous = self.tracker.snapshot()["current_speaker"]
            self.clock.advance(3)
            self.hit(candidate_user=user)
            noise = self.hit(candidate_user="noise", top1_score=0.1)
            self.assertEqual(noise.current_speaker, previous)
            self.assertEqual(noise.consecutive_hits, 0)
            self.assertFalse(self.hit(candidate_user=user).switched)
            result = self.hit(candidate_user=user)
            self.assertTrue(result.switched)
            self.assertEqual((result.previous_speaker, result.current_speaker), (previous, user))

    def test_invalid_evidence_preserves_fresh_state_and_validation_precedes_source_guard(self):
        invalid = [{"ended_at": 9}]
        for field in ("started_at", "ended_at", "top1_score", "top2_score", "margin"):
            invalid.extend({field: value} for value in (float("nan"), float("inf"), -float("inf")))
        # Finite scores can still produce a non-finite derived margin.
        invalid.append({"top1_score": 1e308, "top2_score": -1e308})
        for confirmed in (False, True):
            self.tracker.reset()
            if confirmed:
                self.confirm()
                self.clock.advance(3)
            self.hit(candidate_user="bob")
            before = self.tracker.snapshot()
            for changes in invalid:
                with self.subTest(confirmed=confirmed, changes=changes):
                    result = self.hit(source=EvidenceSource.TEXT_RESCUE, **changes)
                    self.assertEqual(result.reason, "invalid_evidence")
                    self.assertFalse(result.accepted_for_tracking)
                    self.assertEqual(self.tracker.snapshot(), before)

    def test_no_candidate_and_rejected_scores_do_not_refresh_confirmed_state(self):
        for changes in ({"candidate_user": None}, {"top1_score": 0.1}, {"margin": 0.01}):
            self.tracker.reset()
            self.confirm()
            self.clock.advance(10)
            result = self.hit(**changes)
            self.assertEqual(result.current_speaker, "alice")
            self.clock.advance(6)
            self.assertIsNone(self.tracker.snapshot()["current_speaker"])

    def test_evidence_properties_ids_serialization_and_frozen_records(self):
        self.assertEqual(self.evidence.effective_margin, 0.5)
        self.assertEqual(replace(self.evidence, margin=0).effective_margin, 0)
        self.assertEqual(self.evidence.duration_s, 0.25)
        self.assertEqual(replace(self.evidence, ended_at=9).duration_s, 0)
        result = self.hit(candidate_user="  alice  ")
        self.assertIsInstance(result, SpeakerDecision)
        self.assertEqual(result.candidate_speaker, "alice")
        UUID(hex=result.evidence_id, version=4)
        self.assertEqual(self.evidence.evidence_id, "")
        explicit = self.hit(evidence_id="evidence")
        self.assertEqual(explicit.evidence_id, "evidence")
        self.assertNotEqual(result.evidence_id, explicit.evidence_id)
        self.assertEqual(result.to_dict()["status"], "candidate")
        json.dumps(result.to_dict())
        json.dumps(self.tracker.snapshot())
        with self.assertRaises(FrozenInstanceError):
            result.reason = "changed"
        with self.assertRaises(FrozenInstanceError):
            self.evidence.candidate_user = "changed"
        snapshot = self.tracker.snapshot()
        snapshot["current_speaker"] = "changed"
        self.assertEqual(self.tracker.snapshot()["current_speaker"], "alice")

    def test_reset_clears_candidate_and_confirmed_state(self):
        initial = self.tracker.snapshot()
        self.hit()
        self.tracker.reset()
        self.assertEqual(self.tracker.snapshot(), initial)
        self.confirm()
        self.tracker.reset()
        self.assertEqual(self.tracker.snapshot(), initial)
        self.assertFalse(self.hit().switched)

    def test_constructor_validation(self):
        invalid = [{"confirm_hits": value} for value in (0, -1, 1.5, float("inf"), True)]
        invalid += [{"confirm_duration_s": -1}, {"hold_s": -1}, {"stale_timeout_s": 0},
                    {"stale_timeout_s": -1}]
        for field in ("accept_threshold", "min_margin", "switch_threshold", "switch_min_margin",
                      "confirm_duration_s", "hold_s", "stale_timeout_s"):
            invalid.extend({field: value} for value in (float("nan"), float("inf"), -float("inf")))
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                SpeakerTracker(**kwargs)
        tracker = SpeakerTracker(confirm_hits=1, confirm_duration_s=0, hold_s=0, clock=self.clock)
        self.assertTrue(tracker.ingest(self.evidence).switched)

    def test_concurrent_hits_have_exactly_one_initial_confirmation(self):
        barrier = threading.Barrier(8)

        def worker(index):
            barrier.wait(timeout=10)
            results = []
            for count in range(25):
                result = self.hit(audio_id=f"{index}-{count}")
                results.append(result)
                snapshot = self.tracker.snapshot()
                self.assertIn(snapshot["status"], ("candidate", "confirmed"))
            return results

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [result for batch in pool.map(worker, range(8)) for result in batch]
        self.assertEqual(sum(result.switched for result in results), 1)
        self.assertEqual(sum(result.reason == "candidate_accumulating" for result in results), 1)
        self.assertEqual(len({result.evidence_id for result in results}), 200)
        self.assertEqual(self.tracker.snapshot()["current_speaker"], "alice")


if __name__ == "__main__":
    unittest.main()
