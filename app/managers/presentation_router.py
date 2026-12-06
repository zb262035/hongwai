"""One explicitly selected presentation backend; never fail over silently.

Optional control arbitration fences automatic actions before backend execution.
"""
from app.control import ActionProposal, ActionSource, ActionStatus, ControlTarget
from app.managers.html_ppt_manager import HtmlPptManager
import threading


class PresentationRouter:
    def __init__(self, native, html, authority=None):
        self.authority = authority
        self._last_receipt = None
        self.native = native
        self.html = html
        self._backend = None
        self._lock = threading.RLock()

    @property
    def selected_backend(self):
        with self._lock:
            return self._backend

    def select(self, backend):
        if backend not in ("native", "html"):
            return False, "请选择 native 或 html"
        with self._lock:
            self._backend = backend
        return True, "已选择 " + backend

    def get_status(self, probe_native=True):
        with self._lock:
            backend = self._backend
            extra = {} if self.authority is None else {
                "armed": self.authority.armed,
                "control": self.authority.target_state(ControlTarget.PRESENTATION).to_dict(),
                "last_receipt": self._last_receipt.to_dict() if self._last_receipt else None,
            }
            if backend == "html":
                status = self.html.get_status()
                return {**status, **extra, "backend": backend,
                        "running": bool(status.get("connected")),
                        "current_slide": status.get("page"),
                        "click_index": status.get("step"),
                        "total_slides": status.get("total_pages")}
            if backend == "native" and probe_native:
                return {**self.native.get_status(), **extra, "backend": backend}
            return {**extra, "backend": backend, "running": False}

    def execute(self, action, page=None, click=0, required_backend=None, *,
                source=ActionSource.MANUAL, utterance_id=None, evidence_id=None,
                boot_epoch=None, expected_generation=None, issued_monotonic=None, ttl_ms=3000, recognition_session_id=None,
                fence_id=None, capture_age_ms=0):
        with self._lock:
            backend = self._backend
            if backend is None:
                return False, "请先选择演示目标（原生 PPT 或 HTML）"
            if required_backend is not None and backend != required_backend:
                return False, "请求与已选择演示目标不一致"
            if self.authority is not None:
                if action not in ('goto', 'next', 'prev'):
                    return False, "未知演示动作"
                return self._execute_controlled(
                    backend, action, page, click, ActionSource(source), utterance_id,
                    evidence_id, boot_epoch, expected_generation, issued_monotonic, ttl_ms,
                    recognition_session_id, fence_id, capture_age_ms)
            if backend == "html":
                if not self.html.connected:
                    return False, "HTML 演示桥已断开，控制已冻结；不会回退原生 PPT"
                manager = self.html
            else:
                manager = self.native
            if action == "goto":
                if backend == "native" and not click:
                    return manager.jump_to_page(page)
                return manager.goto_state(page, click)
            if action == "next":
                return manager.next_step()
            if action == "prev":
                return manager.prev_step()
            return False, "未知演示动作"

    def _execute_controlled(self, backend, action, page, click, source, utterance_id,
                            evidence_id, boot_epoch, expected_generation, issued_monotonic, ttl_ms,
                            recognition_session_id=None, fence_id=None, capture_age_ms=0):
        authority = self.authority
        receipt = authority.submit(ActionProposal(
            target=ControlTarget.PRESENTATION, action_kind=action,
            desired_state={"page": page, "click": click} if action == 'goto' else action,
            source=source, utterance_id=utterance_id, evidence_id=evidence_id,
            boot_epoch=boot_epoch, expected_generation=expected_generation,
            issued_monotonic=issued_monotonic, ttl_ms=ttl_ms,
            recognition_session_id=recognition_session_id, fence_id=fence_id, capture_age_ms=capture_age_ms))
        self._last_receipt = receipt
        if receipt.status != ActionStatus.REJECTED:
            receipt = authority.mark_executing(receipt.action_id)
            self._last_receipt = receipt
        if receipt.status == ActionStatus.REJECTED:
            return False, f"控制仲裁拒绝: {receipt.reason}"
        manager = self.html if backend == 'html' else self.native
        try:
            if backend == 'html' and not manager.connected:
                self._last_receipt = authority.mark_failed(receipt.action_id, reason='html_disconnected')
                return False, "HTML 演示桥已断开，控制已冻结；不会回退原生 PPT"
            if backend == 'html' and isinstance(manager, HtmlPptManager):
                if action == 'goto':
                    try:
                        page, click = int(page), int(click or 0)
                        if page < 1:
                            raise ValueError()
                    except (TypeError, ValueError):
                        self._last_receipt = authority.mark_failed(receipt.action_id, reason='invalid_target')
                        return False, 'Invalid target'
                outcome = manager.execute_command(action, page=page, click=click)
                ok, msg = outcome['ok'], outcome['message']
                if outcome['status'] == 'completed':
                    observed = {key: outcome.get(key) for key in ('deck_id', 'page', 'step', 'state_seq')}
                    self._last_receipt = authority.mark_completed(receipt.action_id, observed_state=observed)
                elif outcome['status'] == 'unknown':
                    self._last_receipt = authority.mark_unknown(receipt.action_id, reason=outcome.get('reason', ''))
                else:
                    self._last_receipt = authority.mark_failed(receipt.action_id, reason=outcome.get('reason', ''))
                return ok, msg
            if action == 'goto':
                ok, msg = (manager.jump_to_page(page) if backend == 'native' and not click
                           else manager.goto_state(page, click))
            else:
                ok, msg = (manager.next_step() if action == 'next' else manager.prev_step())
            finish = (authority.mark_unknown if not ok and msg == 'step_unverified'
                      else authority.mark_completed if ok else authority.mark_failed)
            self._last_receipt = finish(receipt.action_id, reason=msg)
            return ok, msg
        except Exception:
            self._last_receipt = authority.mark_unknown(receipt.action_id, reason='backend_exception')
            return False, 'Presentation backend outcome unknown'
