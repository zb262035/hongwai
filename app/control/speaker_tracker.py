"""Standalone speaker tracking driven exclusively by voiceprint evidence.

Evidence timestamps measure utterance duration; the injected monotonic clock
governs hold windows and confirmed-speaker freshness. Rejected sources never
refresh identity or interrupt a candidate streak. No evidence is logged.
"""

from collections import OrderedDict
from dataclasses import asdict, dataclass
from enum import Enum
import math
import threading
import time
from typing import Any, Callable, Optional
from uuid import uuid4


class SpeakerStatus(str, Enum):
    UNKNOWN = "unknown"
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"


class EvidenceSource(str, Enum):
    TRACK_PINNED = "track_pinned"
    VOICEPRINT = "voiceprint"
    TEXT_RESCUE = "text_rescue"
    SESSION_SMOOTH = "session_smooth"
    LEGACY_CACHE = "legacy_cache"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class IdentityEvidence:
    audio_id: str
    started_at: float
    ended_at: float
    candidate_user: Optional[str]
    top1_score: float
    top2_score: float = 0.0
    margin: Optional[float] = None
    model_name: str = ""
    source: EvidenceSource = EvidenceSource.VOICEPRINT
    evidence_id: str = ""
    track_id: Optional[str] = None

    @property
    def effective_margin(self) -> float:
        return self.margin if self.margin is not None else self.top1_score - self.top2_score

    @property
    def duration_s(self) -> float:
        return max(0.0, self.ended_at - self.started_at)


@dataclass(frozen=True)
class SpeakerDecision:
    evidence_id: str
    status: SpeakerStatus
    current_speaker: Optional[str]
    candidate_speaker: Optional[str]
    switched: bool
    previous_speaker: Optional[str]
    accepted_for_tracking: bool
    reason: str
    consecutive_hits: int
    accumulated_duration_s: float
    observed_at: float

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["status"] = self.status.value
        return result


class SpeakerTracker:
    def __init__(self, *, accept_threshold: float = 0.50, min_margin: float = 0.10,
                 switch_threshold: float = 0.55, switch_min_margin: float = 0.12,
                 confirm_hits: int = 2, confirm_duration_s: float = 0.0,
                 hold_s: float = 3.0, stale_timeout_s: float = 15.0,
                 max_evidence_age_s: Optional[float] = None,
                 candidate_gap_s: Optional[float] = 6.0, dedup_capacity: int = 256,
                 allow_pinned_track: bool = False, pinned_confirm_hits: int = 1,
                 clock: Callable[[], float] = time.monotonic):
        params = (accept_threshold, min_margin, switch_threshold, switch_min_margin,
                  confirm_duration_s, hold_s, stale_timeout_s)
        if not all(math.isfinite(value) for value in params):
            raise ValueError("tracker parameters must be finite")
        if not isinstance(confirm_hits, int) or isinstance(confirm_hits, bool) or confirm_hits < 1:
            raise ValueError("confirm_hits must be a positive integer")
        if confirm_duration_s < 0 or hold_s < 0 or stale_timeout_s <= 0:
            raise ValueError("invalid tracking duration")
        for value in (max_evidence_age_s, candidate_gap_s):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError("evidence age and candidate gap must be positive and finite")
        if not isinstance(dedup_capacity, int) or isinstance(dedup_capacity, bool) or dedup_capacity < 1:
            raise ValueError("dedup_capacity must be a positive integer")
        if type(pinned_confirm_hits) is not int or pinned_confirm_hits < 1:
            raise ValueError("pinned_confirm_hits must be a positive integer")
        if type(allow_pinned_track) is not bool:
            raise ValueError("allow_pinned_track must be boolean")
        self._allow_pinned_track = allow_pinned_track
        self._pinned_confirm_hits = pinned_confirm_hits
        self._max_evidence_age_s = max_evidence_age_s
        self._candidate_gap_s = candidate_gap_s
        self._dedup_capacity = dedup_capacity
        self._lock = threading.RLock()
        self._clock = clock
        self._accept_threshold = accept_threshold
        self._min_margin = min_margin
        self._switch_threshold = max(accept_threshold, switch_threshold)
        self._switch_min_margin = max(min_margin, switch_min_margin)
        self._confirm_hits = confirm_hits
        self._confirm_duration_s = confirm_duration_s
        self._hold_s = hold_s
        self._stale_timeout_s = stale_timeout_s
        self.reset()

    def _clear_candidate(self) -> None:
        self._candidate: Optional[str] = None
        self._candidate_last_at = None
        self._hits = 0
        self._duration = 0.0

    def reset(self) -> None:
        with self._lock:
            self._seen_audio_ids = OrderedDict()
            self._seen_evidence_ids = OrderedDict()
            self._last_capture_ended_at = None
            self._current: Optional[str] = None
            self._confirmed_at = 0.0
            self._last_confirmed_refresh = 0.0
            self._clear_candidate()

    def _decay(self, now: float) -> None:
        if self._current is not None and now - self._last_confirmed_refresh > self._stale_timeout_s:
            self._current = None
            self._clear_candidate()
        if (self._candidate is not None and self._candidate_gap_s is not None
                and self._candidate_last_at is not None
                and now - self._candidate_last_at > self._candidate_gap_s):
            self._clear_candidate()

    def _status(self) -> SpeakerStatus:
        if self._current is not None:
            return SpeakerStatus.CONFIRMED
        return SpeakerStatus.CANDIDATE if self._candidate is not None else SpeakerStatus.UNKNOWN

    def ingest(self, evidence: IdentityEvidence) -> SpeakerDecision:
        with self._lock:
            now = self._clock()
            self._decay(now)
            evidence_id = evidence.evidence_id or uuid4().hex
            previous = self._current

            def decision(reason: str, accepted: bool = False, *, switched: bool = False,
                         candidate: Optional[str] = None) -> SpeakerDecision:
                return SpeakerDecision(
                    evidence_id, self._status(), self._current,
                    candidate if candidate is not None else self._candidate,
                    switched, previous, accepted, reason, self._hits, self._duration, now,
                )

            if (not all(math.isfinite(value) for value in (
                    evidence.started_at, evidence.ended_at, evidence.top1_score,
                    evidence.top2_score, evidence.effective_margin))
                    or evidence.ended_at < evidence.started_at):
                return decision("invalid_evidence")
            pinned = self._allow_pinned_track and evidence.source == EvidenceSource.TRACK_PINNED
            if evidence.source != EvidenceSource.VOICEPRINT and not pinned:
                return decision("non_voiceprint_source_rejected")
            if ((evidence.audio_id and evidence.audio_id in self._seen_audio_ids)
                    or (evidence.evidence_id and evidence.evidence_id in self._seen_evidence_ids)):
                return decision("duplicate_evidence")
            for seen, key in ((self._seen_audio_ids, evidence.audio_id),
                              (self._seen_evidence_ids, evidence.evidence_id)):
                if key:
                    seen[key] = None
                    if len(seen) > self._dedup_capacity:
                        seen.popitem(last=False)
            if self._max_evidence_age_s is not None:
                if now - evidence.ended_at > self._max_evidence_age_s:
                    return decision("stale_evidence")
                if evidence.ended_at > now + 0.05:
                    return decision("future_evidence")
            if (self._last_capture_ended_at is not None
                    and evidence.ended_at < self._last_capture_ended_at):
                return decision("out_of_order_evidence")
            self._last_capture_ended_at = evidence.ended_at
            candidate = (evidence.candidate_user or "").strip() or None
            if candidate is None:
                self._clear_candidate()
                return decision("no_candidate")
            challenger = self._current is not None and candidate != self._current
            req_score = self._switch_threshold if challenger else self._accept_threshold
            req_margin = self._switch_min_margin if challenger else self._min_margin
            if evidence.top1_score < req_score:
                self._clear_candidate()
                return decision("score_below_threshold")
            if evidence.effective_margin < req_margin:
                self._clear_candidate()
                return decision("margin_below_threshold")
            if candidate == self._current:
                self._last_confirmed_refresh = now
                self._clear_candidate()
                return decision("confirmed_maintained", True)
            if challenger and now - self._confirmed_at < self._hold_s:
                return decision("hold_window_active", candidate=candidate)
            if candidate != self._candidate:
                self._clear_candidate()
                self._candidate = candidate
            self._candidate_last_at = now
            self._hits += 1
            self._duration += evidence.duration_s
            req_hits = self._pinned_confirm_hits if pinned else self._confirm_hits
            if self._hits >= req_hits and self._duration >= self._confirm_duration_s:
                self._current = candidate
                self._confirmed_at = now
                self._last_confirmed_refresh = now
                self._clear_candidate()
                return decision("confirmed_switched" if challenger else "confirmed_initial",
                                True, switched=True)
            return decision("candidate_accumulating", True)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._decay(now)
            return {
                "status": self._status().value,
                "current_speaker": self._current,
                "candidate_speaker": self._candidate,
                "consecutive_hits": self._hits,
                "accumulated_duration_s": self._duration,
                "hold_remaining_s": max(0.0, self._hold_s - (now - self._confirmed_at))
                if self._current is not None else 0.0,
            }
