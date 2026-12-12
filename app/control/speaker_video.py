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


TV2_PROMPT_DEBOUNCE_S = 2.5


class SpeakerVideoController:
    def __init__(self, director_client=None, shadow_log_path=None, ttl_ms: int = 3000,
                 clock=time.monotonic):
        self.director_client = director_client
        self.shadow_log_path = Path(shadow_log_path or Path(__file__).resolve().parents[2] / 'data/logs/speaker_video_shadow.jsonl')
        self.ttl_ms = ttl_ms
        self.clock = clock
        self._log_lock = threading.Lock()
        self._state_lock = threading.RLock()
        # Independent of the request lock. A generation change must be visible
        # while submit_proposal is still waiting for an old receipt.
        self._generation_lock = threading.Lock()
        self._watching = False
        self._current_program = None
        self._applied_program = None
        self._applied_speaker = None
        self._applied_source_id = None
        self._last_mode = None
        self._prompt_emitted_at = {}

    @staticmethod
    def _program(fence):
        if not isinstance(fence, dict) or not isinstance(fence.get('target_generations'), dict):
            return None
        gen = fence['target_generations'].get('program')
        if type(gen) is not int or gen < 0 or not all(
                isinstance(fence.get(k), str) and fence[k]
                for k in ('boot_epoch', 'recognition_session_id', 'fence_id')):
            return None
        return fence['boot_epoch'], fence['recognition_session_id'], gen

    def observe_fence(self, fence):
        """Publish only the live refresher's view, never a queued audio segment's view."""
        program = self._program(fence)
        with self._generation_lock:
            self._watching = True
            if self._current_program != program:
                self._current_program = program
                self._applied_program = self._applied_speaker = self._applied_source_id = None
                self._prompt_emitted_at.clear()

    def _remember(self, program, speaker, source_id, *, prompt=False):
        with self._generation_lock:
            if self._watching and self._current_program != program:
                return
            self._applied_program = program
            self._applied_speaker = speaker
            self._applied_source_id = source_id
            if prompt:
                self._prompt_emitted_at[(speaker, source_id)] = (program, self.clock())

    def handle_decision(self, evidence: IdentityEvidence, decision: SpeakerDecision, *, frozen_fence=None) -> dict:
        with self._state_lock:
            return self._handle_decision(evidence, decision, frozen_fence)

    def _handle_decision(self, evidence, decision, frozen_fence):
        mode = storage.get_auto_video_mode()
        self._last_mode = mode
        if mode != "live":
            with self._generation_lock:
                self._applied_program = self._applied_speaker = self._applied_source_id = None
        if mode == 'off':
            return {'mode': 'off', 'action': 'ignored', 'reason': 'mode_off'}
        program = self._program(frozen_fence)
        if mode == 'live':
            if program is None:
                return {'mode': 'live', 'action': 'rejected', 'reason': 'missing_frozen_fence'}
            if max(0, int(round((self.clock() - evidence.ended_at) * 1000))) > self.ttl_ms:
                return {'mode': 'live', 'action': 'rejected', 'reason': 'stale_capture_age'}
        if not decision.current_speaker:
            return {'mode': mode, 'action': 'noop', 'reason': decision.reason}
        binding = storage.get_speaker_video_binding(decision.current_speaker)
        if not binding or not binding['enabled']:
            return {'mode': mode, 'action': 'noop', 'reason': 'unbound_or_disabled'}
        with self._generation_lock:
            if mode == 'live' and self._watching and program != self._current_program:
                return {'mode': mode, 'action': 'rejected', 'reason': 'stale_generation'}
            fresh_recovery = (mode == 'live' and decision.accepted_for_tracking
                              and decision.status == SpeakerStatus.CONFIRMED
                              and (program != self._applied_program
                                   or decision.current_speaker != self._applied_speaker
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
            return {'mode': mode, 'action': 'shadow', 'source_id': binding['source_id'], 'reason': decision.reason}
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
                self._remember(program, decision.current_speaker, binding['source_id'])
            else:
                self._remember(program, None, None)
            # Return only allowlisted status/reason: never echo arbitrary remote payloads or exceptions.
            safe_reasons = {'disarmed', 'locked', 'stale_fence', 'stale_generation', 'stale_capture_age',
                            'source_not_in_tv1_layout', 'source_offline', 'suppressed', 'source_not_found'}
            out = {'mode': mode, 'action': status, 'status': status, 'source_id': binding['source_id']}
            r_reason = receipt.get('reason') if isinstance(receipt, dict) else None
            if r_reason in safe_reasons:
                out['reason'] = r_reason
            return out
        except Exception:
            return {'mode': mode, 'action': 'director_unreachable', 'status': 'director_unreachable'}

    def trigger_prompt_switch(self, username, matched_prompt, *, audio_id, ended_at,
                              top1_score=0.0, top2_score=0.0, frozen_fence=None, source='ASR') -> dict:
        with self._state_lock:
            mode = storage.get_auto_video_mode()
            if mode == 'off':
                return {'mode': 'off', 'action': 'ignored', 'reason': 'mode_off'}
            binding = storage.get_speaker_video_binding(username)
            if not binding or not binding['enabled']:
                return {'mode': mode, 'action': 'noop', 'reason': 'unbound_or_disabled'}
            source_id = binding['source_id']
            key = (username, source_id)
            now = self.clock()
            program = self._program(frozen_fence) if mode != 'shadow' else None
            with self._generation_lock:
                if mode != 'shadow':
                    if program is None:
                        return {'mode': mode, 'action': 'rejected', 'reason': 'missing_frozen_fence'}
                    if self._watching and program != self._current_program:
                        return {'mode': mode, 'action': 'rejected', 'reason': 'stale_generation'}
                previous = self._prompt_emitted_at.get(key)
                if previous and previous[0] == program and now - previous[1] < TV2_PROMPT_DEBOUNCE_S:
                    return {'mode': mode, 'action': 'debounced', 'source_id': source_id, 'debounced': True}
            if mode == 'shadow':
                record = {'ts': datetime.now(timezone.utc).isoformat(), 'mode': mode,
                          'trigger': 'prompt', 'prompt': matched_prompt, 'source': source,
                          'speaker': username, 'source_id': source_id, 'audio_id': audio_id,
                          'top1_score': top1_score, 'top2_score': top2_score}
                with self._log_lock:
                    self.shadow_log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.shadow_log_path.open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')
                with self._generation_lock:
                    self._prompt_emitted_at[key] = (None, self.clock())
                return {'mode': mode, 'action': 'shadow', 'source_id': source_id, 'reason': 'prompt_matched'}
            try:
                capture_age_ms = max(0, int(round((now - ended_at) * 1000)))
                if capture_age_ms > self.ttl_ms:
                    return {'mode': mode, 'action': 'rejected', 'reason': 'stale_capture_age'}
                fields = _snapshot_fields(frozen_fence, 'program')
                proposal = {'request_id': uuid4().hex, 'target': 'program', 'source': 'auto',
                            'action_kind': 'select_source', 'desired_state': {'source_id': source_id},
                            'utterance_id': audio_id, 'evidence_id': f'prompt:{uuid4().hex}',
                            'ttl_ms': self.ttl_ms, 'capture_age_ms': capture_age_ms, **fields}
                client = self.director_client
                if client is None:
                    return {'mode': mode, 'action': 'rejected', 'reason': 'director_unavailable'}
                receipt = client.submit_proposal(proposal) if hasattr(client, 'submit_proposal') else client(proposal)
                status = receipt.get('status', 'unknown')
                if status not in ('completed', 'rejected', 'failed', 'unknown', 'director_unreachable'):
                    status = 'unknown'
                out = {'mode': mode, 'action': status, 'status': status, 'source_id': source_id}
                safe_reasons = {'disarmed', 'locked', 'target_locked', 'manual_suppressed',
                                'stale_fence', 'stale_generation', 'stale_capture_age', 'source_not_in_tv1_layout',
                                'source_offline', 'suppressed', 'source_not_found'}
                if receipt.get('reason') in safe_reasons:
                    out['reason'] = receipt['reason']
                if status == 'completed':
                    self._remember(program, username, source_id, prompt=True)
                return out
            except Exception:
                return {'mode': mode, 'action': 'director_unreachable', 'status': 'director_unreachable'}
