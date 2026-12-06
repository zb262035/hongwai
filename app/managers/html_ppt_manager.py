"""HTML presentation transport with explicit document identity and ACK outcomes.

Synchronous commands run on worker threads, never on the socket's event loop.
No command is considered complete until the bridge acknowledges its action ID.
"""
import asyncio
from copy import deepcopy
import threading
import time
from uuid import uuid4


class HtmlPptManager:
    def __init__(self, *, ack_timeout_s: float = 1.5, send_timeout_s: float = 0.3):
        self._lock = threading.RLock()
        self._ack_timeout_s = ack_timeout_s
        self._send_timeout_s = send_timeout_s
        self._ws = self._loop = None
        self._bound_deck_id = None
        self._pending_acks = {}
        self._clear_live()

    def _clear_live(self):
        self._page = self._step = self._total = self._deck_id = None
        self._state_seq = 0
        self._last_seen = 0.0
        self._last_ack = None

    def _wake_pending(self, reason):
        for event, holder in self._pending_acks.values():
            holder.clear()
            holder.update(ok=False, status='unknown', reason=reason)
            event.set()
        self._pending_acks.clear()

    def bind_deck(self, deck_id):
        with self._lock:
            self._bound_deck_id = (deck_id or '').strip() or None
            return self._bound_deck_id

    @property
    def bound_deck_id(self):
        with self._lock:
            return self._bound_deck_id

    def attach(self, ws):
        loop = asyncio.get_running_loop()
        with self._lock:
            self._wake_pending('bridge_reconnected')
            self._clear_live()
            self._ws, self._loop = ws, loop

    def detach(self, ws):
        with self._lock:
            if self._ws is ws:
                self._ws = self._loop = None
                self._clear_live()
                self._wake_pending('bridge_disconnected')

    def on_status(self, msg: dict):
        self.on_message(msg)

    def on_message(self, msg: dict):
        with self._lock:
            seq = msg.get('state_seq')
            valid_seq = isinstance(seq, int) and not isinstance(seq, bool)
            stale = valid_seq and seq < self._state_seq
            if not stale:
                for key, attr in (('page', '_page'), ('step', '_step'), ('total_pages', '_total')):
                    if key in msg:
                        setattr(self, attr, msg[key])
                if isinstance(msg.get('deck_id'), str):
                    self._deck_id = msg['deck_id']
                if valid_seq:
                    self._state_seq = seq
                self._last_seen = time.time()
            if msg.get('type') == 'ack' and isinstance(msg.get('action_id'), str):
                # A stale state report may still acknowledge an outstanding action.
                self._last_ack = deepcopy(msg)
                pending = self._pending_acks.get(msg['action_id'])
                if pending and not pending[0].is_set():
                    pending[1].update(deepcopy(msg))
                    pending[0].set()

    @property
    def connected(self):
        with self._lock:
            return self._ws is not None

    def get_status(self):
        with self._lock:
            return dict(connected=self._ws is not None, page=self._page, step=self._step,
                        total_pages=self._total, deck_id=self._deck_id,
                        bound_deck_id=self._bound_deck_id, state_seq=self._state_seq,
                        last_seen=self._last_seen or None, last_ack=deepcopy(self._last_ack))

    def execute_command(self, action: str, *, page=None, click=0):
        def result(ok, status, reason='', **extra):
            return dict(ok=ok, status=status, reason=reason,
                        message='HTML action confirmed' if ok else 'HTML action ' + reason, **extra)

        with self._lock:
            ws, loop = self._ws, self._loop
            if ws is None:
                return result(False, 'failed', 'bridge_disconnected')
            bound = self._bound_deck_id
            if bound is not None and self._deck_id != bound:
                return result(False, 'failed', 'deck_mismatch')
            # Blocking on this loop would prevent both sending and receiving ACKs.
            try:
                if asyncio.get_running_loop() is loop:
                    return result(False, 'failed', 'worker_thread_required')
            except RuntimeError:
                pass
            action_id = uuid4().hex
            payload = dict(action=action, action_id=action_id)
            if action == 'goto':
                payload.update(page=page, click=click)
            if bound is not None:
                payload['expected_deck_id'] = bound
            event, holder = threading.Event(), {}
            self._pending_acks[action_id] = (event, holder)
        future = None
        try:
            future = asyncio.run_coroutine_threadsafe(ws.send_json(payload), loop)
            future.result(timeout=self._send_timeout_s)
            event.wait(timeout=self._ack_timeout_s)
            with self._lock:
                if not event.is_set():
                    return result(False, 'unknown', 'ack_timeout', action_id=action_id)
                ack = deepcopy(holder)
                current_bound = self._bound_deck_id
            if ack.get('status') == 'unknown':
                return result(False, 'unknown', ack['reason'], action_id=action_id)
            if ack.get('ok') is not True:
                return result(False, 'failed', ack.get('reason') or 'ack_failed', action_id=action_id)
            if any(pin is not None and ack.get('deck_id') != pin for pin in (bound, current_bound)):
                return result(False, 'failed', 'deck_mismatch', action_id=action_id)
            return result(True, 'completed', action_id=action_id,
                          **{key: ack.get(key) for key in ('deck_id', 'page', 'step', 'state_seq')})
        except Exception:
            if future is not None:
                future.cancel()
            # Send failure can occur after delivery; never assume non-execution.
            with self._lock:
                reason = holder.get('reason') if holder.get('status') == 'unknown' else 'send_failed'
            return result(False, 'unknown', reason, action_id=action_id)
        finally:
            with self._lock:
                self._pending_acks.pop(action_id, None)

    def goto_state(self, page, click=0):
        try:
            page, click = int(page), int(click or 0)
        except (TypeError, ValueError):
            return False, 'Invalid target'
        if page < 1:
            return False, 'page must be >= 1'
        outcome = self.execute_command('goto', page=page, click=click)
        return outcome['ok'], outcome['message']

    def next_step(self):
        outcome = self.execute_command('next')
        return outcome['ok'], outcome['message']

    def prev_step(self):
        outcome = self.execute_command('prev')
        return outcome['ok'], outcome['message']
