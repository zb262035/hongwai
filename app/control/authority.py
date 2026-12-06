"""Thread-safe, in-memory arbitration; no execution or hardware dependencies.

All returned records are detached copies. Receipt eviction never removes dedup
entries: an unconfirmed or failed non-idempotent command must not be retried
blindly. Dedup windows are half-open: an entry expires at its deadline.
"""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
import json
import threading
import time
from typing import Any, Callable, Optional
from uuid import uuid4


class ControlTarget(str, Enum):
    PROGRAM = "program"
    LAYOUT = "layout"
    PRESENTATION = "presentation"
    IR = "ir"


class ActionStatus(str, Enum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ActionSource(str, Enum):
    MANUAL = "manual"
    AUTO = "auto"


@dataclass(frozen=True)
class ActionProposal:
    target: ControlTarget
    action_kind: str
    desired_state: Any
    source: ActionSource = ActionSource.AUTO
    request_id: str = ""
    action_id: str = ""
    utterance_id: Optional[str] = None
    evidence_id: Optional[str] = None
    boot_epoch: Optional[str] = None
    expected_generation: Optional[int] = None
    issued_monotonic: Optional[float] = None
    ttl_ms: Optional[int] = None
    payload: dict[str, Any] = field(default_factory=dict)
    recognition_session_id: Optional[str] = None
    fence_id: Optional[str] = None
    capture_age_ms: Optional[int] = None


@dataclass
class ActionReceipt:
    action_id: str
    request_id: str
    boot_epoch: str
    target: ControlTarget
    generation: int
    source: ActionSource
    action_kind: str
    status: ActionStatus
    reason: str
    created_monotonic: float
    updated_monotonic: float
    observed_state: Optional[dict[str, Any]] = None

    recognition_session_id: Optional[str] = None
    submitted_at_ms: int = 0
    updated_at_ms: int = 0
    executing_at_ms: Optional[int] = None
    exec_deadline_ms: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        for key in ("target", "source", "status"):
            result[key] = result[key].value
        return result


@dataclass
class TargetState:
    target: ControlTarget
    generation: int = 0
    locked: bool = False
    locked_by: Optional[str] = None
    suppress_until: float = 0.0
    suppressed: bool = False
    observed_state: Optional[dict[str, Any]] = None
    last_action_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["target"] = self.target.value
        return result


@dataclass(frozen=True)
class FenceRecord:
    boot_epoch: str
    recognition_session_id: str
    fence_id: str
    target_generations: dict[str, int]
    issued_at_ms: int
    expires_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Admission:
    proposal: ActionProposal
    fence: Optional[FenceRecord]
    deadline_ms: int


class ControlAuthority:
    """One atomic authority; clock is monotonic seconds for legacy callers.

    Wire deadlines use integer milliseconds. Explicit request IDs retain their
    receipt for the boot lifetime, independently of the bounded recent FIFO.
    Transport authentication is the caller's responsibility.
    """

    def __init__(self, *, armed: bool = False, boot_epoch: Optional[str] = None,
                 dedup_ttl_s: float = 10.0, max_receipts: int = 512,
                 clock: Callable[[], float] = time.monotonic,
                 strict_fencing: bool = False, dedup_ttl_ms: Optional[int] = None,
                 exec_timeout_ms: int = 2000):
        if max_receipts <= 0:
            raise ValueError("max_receipts must be positive")
        if dedup_ttl_s < 0 or (dedup_ttl_ms is not None and dedup_ttl_ms < 0):
            raise ValueError("dedup TTL must be nonnegative")
        if type(exec_timeout_ms) is not int or exec_timeout_ms <= 0:
            raise ValueError("exec_timeout_ms must be positive")
        self._lock = threading.RLock()
        self._clock = clock
        self._armed = armed
        self._boot_epoch = boot_epoch if boot_epoch is not None else uuid4().hex
        self.strict_fencing = strict_fencing
        self._recognition_session_id = None
        self._session_ids = set()
        self._fence_ids = set()
        self._fences: dict[str, FenceRecord] = {}
        self._dedup_ttl_ms = (round(dedup_ttl_s * 1000) if dedup_ttl_ms is None
                              else dedup_ttl_ms)
        self._exec_timeout_ms = exec_timeout_ms
        self._max_receipts = max_receipts
        self._targets = {target: TargetState(target) for target in ControlTarget}
        self._receipts: OrderedDict[str, ActionReceipt] = OrderedDict()
        self._requests: dict[str, tuple[str, ActionReceipt]] = {}
        self._admissions: dict[str, _Admission] = {}
        self._dedup: dict[tuple[str, str, str, str], int] = {}

    def _now_ms(self):
        return round(self._clock() * 1000)

    @property
    def boot_epoch(self) -> str:
        return self._boot_epoch

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._armed

    @property
    def recognition_session_id(self) -> Optional[str]:
        with self._lock:
            return self._recognition_session_id

    def capture_auto_fence(self, target: ControlTarget) -> tuple[str, int, float]:
        """Legacy standalone tuple; not a strict server-issued fence."""
        with self._lock:
            return self._boot_epoch, self._targets[target].generation, self._clock()

    def _set_armed(self, armed):
        self._armed = armed
        for state in self._targets.values():
            state.generation += 1

    def disarm(self, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._set_armed(False)
            return self.snapshot()

    def arm(self, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._set_armed(True)
            return self.snapshot()

    def rotate_recognition_session(self, recognition_session_id=None):
        """Optional literal ID is for deterministic tests, never caller auth."""
        with self._lock:
            session = recognition_session_id if recognition_session_id is not None else uuid4().hex
            if not isinstance(session, str) or not session or session in self._session_ids:
                raise ValueError("invalid_recognition_session")
            self._session_ids.add(session)
            self._recognition_session_id = session
            self._fences.clear()
            self._set_armed(False)
            return self.snapshot()

    def issue_fence(self, ttl_ms: int, *, fence_id=None) -> FenceRecord:
        with self._lock:
            if self._recognition_session_id is None:
                raise ValueError("missing_recognition_session")
            if type(ttl_ms) is not int or ttl_ms <= 0:
                raise ValueError("invalid_ttl")
            identifier = fence_id if fence_id is not None else uuid4().hex
            if not isinstance(identifier, str) or not identifier or identifier in self._fence_ids:
                raise ValueError("invalid_fence_id")
            now = self._now_ms()
            fence = FenceRecord(self.boot_epoch, self._recognition_session_id, identifier,
                                {t.value: s.generation for t, s in self._targets.items()},
                                now, now + ttl_ms)
            self._fence_ids.add(identifier)
            self._fences[identifier] = fence
            return deepcopy(fence)

    def manual_override(self, target: ControlTarget, *, suppress_s: float = 0.0,
                        suppress_ms: Optional[int] = None,
                        actor: str = "operator", reason: str = "") -> TargetState:
        with self._lock:
            state = self._targets[target]
            state.generation += 1
            duration = round(suppress_s * 1000) if suppress_ms is None else suppress_ms
            if duration > 0:
                state.suppress_until = max(state.suppress_until,
                                           (self._now_ms() + duration) / 1000)
            return self.target_state(target)

    def manual_lock(self, target: ControlTarget, *, actor: str = "operator",
                    reason: str = "") -> TargetState:
        with self._lock:
            state = self._targets[target]
            state.generation += 1
            state.locked = True
            state.locked_by = actor
            return self.target_state(target)

    def resume_auto(self, target: ControlTarget, *, actor: str = "operator",
                    reason: str = "") -> TargetState:
        with self._lock:
            state = self._targets[target]
            state.locked = False
            state.locked_by = None
            state.suppress_until = 0.0
            return self.target_state(target)

    def _gate(self, state: TargetState, now_ms: int) -> str:
        if not self._armed:
            return "disarmed"
        if state.locked:
            return "target_locked"
        if now_ms < round(state.suppress_until * 1000):
            return "manual_suppressed"
        return ""

    @staticmethod
    def _canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False)

    @staticmethod
    def _wire_value(value):
        if type(value) in (str, int, bool, type(None)):
            return True
        if type(value) is list:
            return all(ControlAuthority._wire_value(v) for v in value)
        if type(value) is dict:
            return all(type(k) is str and ControlAuthority._wire_value(v)
                       for k, v in value.items())
        return False

    def _normalize(self, proposal):
        try:
            proposal = replace(deepcopy(proposal), target=ControlTarget(proposal.target),
                               source=ActionSource(proposal.source))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid_proposal") from None
        # Existing standalone callers omit IDs and capture age. Strict wire
        # proposals must supply them; MANUAL does not use AUTO timing/fences.
        if self.strict_fencing:
            if not all(isinstance(v, str) and v for v in
                       (proposal.request_id, proposal.action_kind)):
                raise ValueError("invalid_proposal")
            if not self._wire_value(proposal.desired_state) or not self._wire_value(proposal.payload):
                raise ValueError("invalid_proposal")
            if proposal.source == ActionSource.AUTO:
                if type(proposal.ttl_ms) is not int or type(proposal.capture_age_ms) is not int:
                    raise ValueError("invalid_proposal")
                if proposal.expected_generation is not None and (
                        type(proposal.expected_generation) is not int or proposal.expected_generation < 0):
                    raise ValueError("invalid_proposal")
                for value in (proposal.boot_epoch, proposal.recognition_session_id,
                              proposal.fence_id, proposal.utterance_id):
                    if value is not None and (not isinstance(value, str) or not value):
                        raise ValueError("invalid_proposal")
        return replace(proposal, ttl_ms=3000 if proposal.ttl_ms is None else proposal.ttl_ms,
                       capture_age_ms=0 if proposal.capture_age_ms is None else proposal.capture_age_ms)

    def _validate_auto(self, proposal, state, now):
        reason = self._gate(state, now)
        if reason:
            return reason, None
        if self.strict_fencing and any(v is None for v in (
                proposal.boot_epoch, proposal.recognition_session_id, proposal.fence_id,
                proposal.expected_generation)):
            return "missing_fence_fields", None
        if proposal.boot_epoch is not None and proposal.boot_epoch != self.boot_epoch:
            return "stale_boot_epoch", None
        if (proposal.recognition_session_id is not None and
                proposal.recognition_session_id != self._recognition_session_id):
            return "stale_recognition_session", None
        fence = None
        if proposal.fence_id is not None:
            fence = self._fences.get(proposal.fence_id)
            if fence is None or (proposal.boot_epoch is not None and fence.boot_epoch != proposal.boot_epoch) or (
                    proposal.recognition_session_id is not None and
                    fence.recognition_session_id != proposal.recognition_session_id):
                return "unknown_fence", None
            if now > fence.expires_at_ms:
                return "fence_expired", fence
        if proposal.expected_generation is not None:
            if proposal.expected_generation < state.generation:
                return "stale_generation", fence
            if proposal.expected_generation > state.generation:
                return "invalid_generation", fence
        if fence is not None and fence.target_generations[proposal.target.value] != state.generation:
            return "stale_generation", fence
        if (proposal.ttl_ms <= 0 or proposal.capture_age_ms < 0 or
                proposal.capture_age_ms > proposal.ttl_ms):
            return "expired", fence
        if (not self.strict_fencing and proposal.issued_monotonic is not None and
                now - round(proposal.issued_monotonic * 1000) > proposal.ttl_ms):
            return "expired", fence
        return "", fence

    def submit(self, proposal: ActionProposal) -> ActionReceipt:
        with self._lock:
            proposal = self._normalize(proposal)
            semantic = asdict(proposal)
            semantic.pop("action_id")  # harness allocation hint, not proposal semantics
            semantic.pop("request_id")
            fingerprint = self._canonical(semantic)
            if proposal.request_id in self._requests:
                prior_fingerprint, receipt = self._requests[proposal.request_id]
                result = deepcopy(receipt)
                if prior_fingerprint != fingerprint:
                    result.status = ActionStatus.REJECTED
                    result.reason = "request_id_conflict"
                return result
            now = self._now_ms()
            action_id = proposal.action_id or uuid4().hex
            if self._lookup(action_id) is not None:
                raise ValueError("action_id already exists")
            state = self._targets[proposal.target]
            fence = None
            reason = ""
            if proposal.source == ActionSource.MANUAL:
                state.generation += 1
            else:
                reason, fence = self._validate_auto(proposal, state, now)
                self._dedup = {k: d for k, d in self._dedup.items() if now < d}
                if not reason and proposal.utterance_id:
                    key = (proposal.utterance_id, proposal.target.value, proposal.action_kind,
                           self._canonical(proposal.desired_state))
                    if key in self._dedup:
                        reason = "duplicate_utterance_action"
                    else:
                        self._dedup[key] = now + self._dedup_ttl_ms
            receipt = ActionReceipt(
                action_id, proposal.request_id or uuid4().hex, self.boot_epoch,
                proposal.target, state.generation, proposal.source, proposal.action_kind,
                ActionStatus.REJECTED if reason else ActionStatus.ACCEPTED,
                reason, now / 1000, now / 1000,
                recognition_session_id=(proposal.recognition_session_id
                                        if proposal.source == ActionSource.AUTO else None),
                submitted_at_ms=now, updated_at_ms=now)
            self._receipts[action_id] = receipt
            if proposal.request_id:
                self._requests[proposal.request_id] = (fingerprint, receipt)
            if not reason and proposal.source == ActionSource.AUTO:
                deadline = now + proposal.ttl_ms - proposal.capture_age_ms
                if not self.strict_fencing and proposal.issued_monotonic is not None:
                    deadline = min(deadline, round(proposal.issued_monotonic * 1000) + proposal.ttl_ms)
                self._admissions[action_id] = _Admission(proposal, deepcopy(fence), deadline)
            while len(self._receipts) > self._max_receipts:
                evicted_id, evicted = self._receipts.popitem(last=False)
                if evicted.request_id not in self._requests:
                    self._admissions.pop(evicted_id, None)
            if not reason:
                state.last_action_id = action_id
            return deepcopy(receipt)

    def _lookup(self, action_id):
        receipt = self._receipts.get(action_id)
        if receipt is not None:
            return receipt
        return next((r for _, r in self._requests.values() if r.action_id == action_id), None)

    def _require(self, action_id: str, status: ActionStatus) -> ActionReceipt:
        receipt = self._lookup(action_id)
        if receipt is None:
            raise KeyError("action_not_found")
        if receipt.status != status:
            raise ValueError("invalid_action_state")
        return receipt

    @staticmethod
    def _touch(receipt, now):
        receipt.updated_at_ms = now
        receipt.updated_monotonic = now / 1000

    def mark_executing(self, action_id: str) -> ActionReceipt:
        with self._lock:
            receipt = self._require(action_id, ActionStatus.ACCEPTED)
            now = self._now_ms()
            reason = ""
            if receipt.source == ActionSource.AUTO:
                state = self._targets[receipt.target]
                admission = self._admissions[action_id]
                reason = self._gate(state, now)
                if not reason and (admission.proposal.recognition_session_id is not None and
                                   receipt.recognition_session_id != self._recognition_session_id):
                    reason = "stale_recognition_session"
                if not reason and admission.fence is not None and now > admission.fence.expires_at_ms:
                    reason = "fence_expired"
                if not reason and receipt.generation != state.generation:
                    reason = "stale_generation"
                if not reason and now > admission.deadline_ms:
                    reason = "expired"
            receipt.status = ActionStatus.REJECTED if reason else ActionStatus.EXECUTING
            receipt.reason = reason + "_before_execute" if reason else ""
            self._touch(receipt, now)
            self._admissions.pop(action_id, None)
            if not reason:
                receipt.executing_at_ms = now
                receipt.exec_deadline_ms = now + self._exec_timeout_ms
            return deepcopy(receipt)

    def _finish(self, action_id: str, status: ActionStatus, reason: str,
                observed_state: Optional[dict[str, Any]] = None) -> ActionReceipt:
        with self._lock:
            receipt = self._require(action_id, ActionStatus.EXECUTING)
            observed = deepcopy(observed_state)
            receipt.status = status
            receipt.reason = reason
            self._touch(receipt, self._now_ms())
            if observed is not None:
                receipt.observed_state = observed
                self._targets[receipt.target].observed_state = deepcopy(observed)
            return deepcopy(receipt)

    def mark_completed(self, action_id: str, *, reason: str = "",
                       observed_state: Optional[dict[str, Any]] = None) -> ActionReceipt:
        return self._finish(action_id, ActionStatus.COMPLETED, reason, observed_state)

    def mark_failed(self, action_id: str, *, reason: str = "") -> ActionReceipt:
        return self._finish(action_id, ActionStatus.FAILED, reason)

    def mark_unknown(self, action_id: str, *, reason: str = "") -> ActionReceipt:
        return self._finish(action_id, ActionStatus.UNKNOWN, reason)

    def report_result(self, action_id, reporter_session_id, outcome, reason="", observed_state=None):
        with self._lock:
            receipt = self._lookup(action_id)
            if receipt is None:
                raise KeyError("action_not_found")
            if (receipt.source != ActionSource.AUTO or receipt.recognition_session_id is None or
                    reporter_session_id != receipt.recognition_session_id):
                raise ValueError("forbidden_reporter")
            self.expire_inflight(self._now_ms())
            self._require(action_id, ActionStatus.EXECUTING)
            if outcome not in ("completed", "failed", "unknown"):
                raise ValueError("invalid_outcome")
            if self.strict_fencing and not self._wire_value(observed_state):
                raise ValueError("invalid_observed_state")
            return self._finish(action_id, ActionStatus(outcome), reason, observed_state)

    def expire_inflight(self, now_ms=None):
        with self._lock:
            now = self._now_ms() if now_ms is None else now_ms
            receipts = {r.action_id: r for r in self._receipts.values()}
            receipts.update({r.action_id: r for _, r in self._requests.values()})
            expired = []
            for receipt in receipts.values():
                if (receipt.status == ActionStatus.EXECUTING and
                        now > receipt.exec_deadline_ms):
                    receipt.status = ActionStatus.UNKNOWN
                    receipt.reason = "execution_timeout"
                    self._touch(receipt, now)
                    expired.append(deepcopy(receipt))
            return expired

    def update_observed_state(self, target: ControlTarget,
                              observed_state: dict[str, Any]) -> TargetState:
        with self._lock:
            if self.strict_fencing and not self._wire_value(observed_state):
                raise ValueError("invalid_observed_state")
            self._targets[target].observed_state = deepcopy(observed_state)
            return self.target_state(target)

    def get_receipt(self, action_id: str) -> Optional[ActionReceipt]:
        with self._lock:
            return deepcopy(self._lookup(action_id))

    def get_receipt_by_request_id(self, request_id: str) -> Optional[ActionReceipt]:
        with self._lock:
            item = self._requests.get(request_id)
            return deepcopy(item[1]) if item else None

    def target_state(self, target: ControlTarget) -> TargetState:
        with self._lock:
            state = deepcopy(self._targets[target])
            state.suppressed = self._now_ms() < round(state.suppress_until * 1000)
            return state

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "boot_epoch": self._boot_epoch,
                "armed": self._armed,
                "recognition_session_id": self._recognition_session_id,
                "targets": {target.value: self.target_state(target).to_dict() for target in ControlTarget},
                "receipts": [receipt.to_dict() for receipt in self._receipts.values()],
            }
