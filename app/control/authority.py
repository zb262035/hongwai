"""Thread-safe, in-memory arbitration; no execution or hardware dependencies.

All returned records are detached copies. Receipt eviction never removes dedup
entries: an unconfirmed or failed non-idempotent command must not be retried
blindly. Dedup windows are half-open: an entry expires at its deadline.
"""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict, dataclass, field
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
    ttl_ms: int = 3000
    payload: dict[str, Any] = field(default_factory=dict)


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


class ControlAuthority:
    def __init__(self, *, armed: bool = False, boot_epoch: Optional[str] = None,
                 dedup_ttl_s: float = 10.0, max_receipts: int = 512,
                 clock: Callable[[], float] = time.monotonic):
        if max_receipts <= 0:
            raise ValueError("max_receipts must be positive")
        if dedup_ttl_s < 0:
            raise ValueError("dedup_ttl_s must be nonnegative")
        self._lock = threading.RLock()
        self._clock = clock
        self._armed = armed
        self._boot_epoch = boot_epoch if boot_epoch is not None else uuid4().hex
        self._dedup_ttl_s = dedup_ttl_s
        self._max_receipts = max_receipts
        self._targets = {target: TargetState(target) for target in ControlTarget}
        self._receipts: OrderedDict[str, ActionReceipt] = OrderedDict()
        self._deadlines: dict[str, float] = {}
        self._dedup: dict[tuple[str, str, str, str], float] = {}

    @property
    def boot_epoch(self) -> str:
        return self._boot_epoch

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._armed

    def capture_auto_fence(self, target: ControlTarget) -> tuple[str, int, float]:
        with self._lock:
            return self._boot_epoch, self._targets[target].generation, self._clock()

    def disarm(self, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._armed = False
            return self.snapshot()

    def arm(self, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._armed = True
            return self.snapshot()

    def manual_override(self, target: ControlTarget, *, suppress_s: float = 0.0,
                        actor: str = "operator", reason: str = "") -> TargetState:
        with self._lock:
            state = self._targets[target]
            state.generation += 1
            if suppress_s > 0:
                state.suppress_until = max(state.suppress_until, self._clock() + suppress_s)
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

    def _gate(self, state: TargetState, now: float) -> str:
        if not self._armed:
            return "disarmed"
        if state.locked:
            return "target_locked"
        if now < state.suppress_until:
            return "manual_suppressed"
        return ""

    def submit(self, proposal: ActionProposal) -> ActionReceipt:
        with self._lock:
            now = self._clock()
            action_id = proposal.action_id or uuid4().hex
            if action_id in self._receipts:
                raise ValueError("action_id already exists")
            state = self._targets[proposal.target]
            reason = ""
            if proposal.source == ActionSource.MANUAL:
                state.generation += 1
            else:
                reason = self._gate(state, now)
                if not reason and proposal.boot_epoch is not None and proposal.boot_epoch != self._boot_epoch:
                    reason = "stale_boot_epoch"
                if not reason and proposal.expected_generation is not None:
                    if proposal.expected_generation < state.generation:
                        reason = "stale_generation"
                    elif proposal.expected_generation > state.generation:
                        reason = "invalid_generation"
                issued = proposal.issued_monotonic if proposal.issued_monotonic is not None else now
                if not reason and (proposal.ttl_ms <= 0 or (now - issued) * 1000.0 > proposal.ttl_ms):
                    reason = "expired"
                self._dedup = {key: deadline for key, deadline in self._dedup.items() if now < deadline}
                if not reason and proposal.utterance_id:
                    canonical = json.dumps(proposal.desired_state, sort_keys=True,
                                           separators=(",", ":"), ensure_ascii=False)
                    key = (proposal.utterance_id, proposal.target.value, proposal.action_kind, canonical)
                    if key in self._dedup:
                        reason = "duplicate_utterance_action"
                    else:
                        self._dedup[key] = now + self._dedup_ttl_s
            receipt = ActionReceipt(
                action_id, proposal.request_id or uuid4().hex, self._boot_epoch,
                proposal.target, state.generation, proposal.source, proposal.action_kind,
                ActionStatus.REJECTED if reason else ActionStatus.ACCEPTED,
                reason, now, now,
            )
            self._receipts[action_id] = receipt
            if not reason and proposal.source == ActionSource.AUTO:
                self._deadlines[action_id] = issued + proposal.ttl_ms / 1000.0
            while len(self._receipts) > self._max_receipts:
                evicted_id, _ = self._receipts.popitem(last=False)
                self._deadlines.pop(evicted_id, None)
            if not reason:
                state.last_action_id = action_id
            return deepcopy(receipt)

    def _require(self, action_id: str, status: ActionStatus) -> ActionReceipt:
        receipt = self._receipts[action_id]
        if receipt.status != status:
            raise ValueError("invalid action transition")
        return receipt

    def mark_executing(self, action_id: str) -> ActionReceipt:
        with self._lock:
            receipt = self._require(action_id, ActionStatus.ACCEPTED)
            now = self._clock()
            reason = ""
            if receipt.source == ActionSource.AUTO:
                state = self._targets[receipt.target]
                reason = self._gate(state, now)
                if not reason and receipt.generation != state.generation:
                    reason = "stale_generation"
                if not reason and now > self._deadlines[action_id]:
                    reason = "expired"
            receipt.status = ActionStatus.REJECTED if reason else ActionStatus.EXECUTING
            receipt.reason = reason + "_before_execute" if reason else ""
            if reason:
                self._deadlines.pop(action_id, None)
            receipt.updated_monotonic = now
            return deepcopy(receipt)

    def _finish(self, action_id: str, status: ActionStatus, reason: str,
                observed_state: Optional[dict[str, Any]] = None) -> ActionReceipt:
        with self._lock:
            receipt = self._require(action_id, ActionStatus.EXECUTING)
            observed = deepcopy(observed_state)
            receipt.status = status
            receipt.reason = reason
            receipt.updated_monotonic = self._clock()
            self._deadlines.pop(action_id, None)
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

    def update_observed_state(self, target: ControlTarget,
                              observed_state: dict[str, Any]) -> TargetState:
        with self._lock:
            self._targets[target].observed_state = deepcopy(observed_state)
            return self.target_state(target)

    def get_receipt(self, action_id: str) -> Optional[ActionReceipt]:
        with self._lock:
            return deepcopy(self._receipts.get(action_id))

    def target_state(self, target: ControlTarget) -> TargetState:
        with self._lock:
            state = deepcopy(self._targets[target])
            state.suppressed = self._clock() < state.suppress_until
            return state

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "boot_epoch": self._boot_epoch,
                "armed": self._armed,
                "targets": {target.value: self.target_state(target).to_dict() for target in ControlTarget},
                "receipts": [receipt.to_dict() for receipt in self._receipts.values()],
            }
