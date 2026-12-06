"""Immediate speaker/video policy. No pending switches, retries, or replay state."""
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from uuid import uuid4

from app import storage
from app.control.director_client import _snapshot_fields
from app.control.speaker_tracker import IdentityEvidence, SpeakerDecision, SpeakerStatus


class SpeakerVideoController:
    def __init__(self, director_client=None, shadow_log_path=None, ttl_ms: int = 3000,
                 clock=time.monotonic):
        self.director_client = director_client
        self.shadow_log_path = Path(shadow_log_path or Path(__file__).resolve().parents[2] / 'data/logs/speaker_video_shadow.jsonl')
        self.ttl_ms = ttl_ms
        self.clock = clock
        self._log_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._applied_speaker = None
        self._applied_source_id = None
        self._last_mode = None

    def handle_decision(self, evidence: IdentityEvidence, decision: SpeakerDecision, *, frozen_fence=None) -> dict:
        with self._state_lock:
            return self._handle_decision(evidence, decision, frozen_fence)

    def _handle_decision(self, evidence, decision, frozen_fence):
        mode = storage.get_auto_video_mode()
        self._last_mode = mode
        if mode != "live":
            self._applied_speaker = None
            self._applied_source_id = None
        if mode == 'off':
            return {'mode': 'off', 'action': 'ignored', 'reason': 'mode_off'}
        if mode == 'live':
            if (not isinstance(frozen_fence, dict)
                    or any(not isinstance(frozen_fence.get(k), str) or not frozen_fence[k]
                           for k in ('boot_epoch', 'recognition_session_id', 'fence_id'))
                    or not isinstance(frozen_fence.get('target_generations'), dict)
                    or type(frozen_fence['target_generations'].get('program')) is not int
                    or frozen_fence['target_generations']['program'] < 0):
                return {'mode': 'live', 'action': 'rejected', 'reason': 'missing_frozen_fence'}
            if max(0, int(round((self.clock() - evidence.ended_at) * 1000))) > self.ttl_ms:
                return {'mode': 'live', 'action': 'rejected', 'reason': 'stale_capture_age'}
        if not decision.current_speaker:
            return {'mode': mode, 'action': 'noop', 'reason': decision.reason}
        binding = storage.get_speaker_video_binding(decision.current_speaker)
        if not binding or not binding['enabled']:
            return {'mode': mode, 'action': 'noop', 'reason': 'unbound_or_disabled'}
        fresh_recovery = (mode == 'live' and decision.accepted_for_tracking
                          and decision.status == SpeakerStatus.CONFIRMED
                          and (decision.current_speaker != self._applied_speaker
                               or binding['source_id'] != self._applied_source_id))
        if not decision.switched and not fresh_recovery:
            return {'mode': mode, 'action': 'noop', 'reason': decision.reason}
        latency_ms = max(0.0, (self.clock() - evidence.ended_at) * 1000.0)
        capture_age_ms = max(0, int(round(latency_ms)))
        if mode == 'shadow':
            record = {'ts': datetime.now(timezone.utc).isoformat(), 'mode': mode,
                      'evidence_id': decision.evidence_id, 'audio_id': evidence.audio_id,
                      'speaker': decision.current_speaker, 'previous_speaker': decision.previous_speaker,
                      'source_id': binding['source_id'], 'top1_score': evidence.top1_score,
                      'top2_score': evidence.top2_score, 'margin': evidence.effective_margin,
                      'latency_ms': round(latency_ms, 2), 'would_switch': True, 'reason': decision.reason}
            with self._log_lock:
                self.shadow_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.shadow_log_path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')
            return {'mode': mode, 'action': 'shadow', 'reason': decision.reason}
        client = self.director_client
        if client is None:
            return {'mode': mode, 'action': 'rejected', 'reason': 'director_unavailable'}
        try:
            fields = _snapshot_fields(frozen_fence, 'program')
            proposal = {'request_id': uuid4().hex, 'target': 'program', 'source': 'auto',
                        'action_kind': 'select_source', 'desired_state': {'source_id': binding['source_id']},
                        'utterance_id': evidence.audio_id, 'evidence_id': decision.evidence_id,
                        'ttl_ms': self.ttl_ms, 'capture_age_ms': capture_age_ms, **fields}
            receipt = (client.submit_proposal(proposal) if hasattr(client, 'submit_proposal')
                       else client(proposal))
            status = receipt.get('status', 'unknown')
            if status not in ('completed', 'rejected', 'failed', 'unknown', 'director_unreachable'):
                status = 'unknown'
            if status == 'completed':
                self._applied_speaker = decision.current_speaker
                self._applied_source_id = binding['source_id']
            else:
                self._applied_speaker = None
                self._applied_source_id = None
            # Return only status: never echo arbitrary remote payloads or exceptions.
            return {'mode': mode, 'action': status, 'status': status}
        except Exception:
            return {'mode': mode, 'action': 'director_unreachable', 'status': 'director_unreachable'}
