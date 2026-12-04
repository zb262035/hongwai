"""One explicitly selected presentation backend; never fail over silently.

H0 pins the backend. Native document identity and HTML action ACK are P2 work.
"""
import threading


class PresentationRouter:
    def __init__(self, native, html):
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
            if backend == "html":
                status = self.html.get_status()
                return {**status, "backend": backend,
                        "running": bool(status.get("connected")),
                        "current_slide": status.get("page"),
                        "click_index": status.get("step"),
                        "total_slides": status.get("total_pages")}
            if backend == "native" and probe_native:
                return {**self.native.get_status(), "backend": backend}
            return {"backend": backend, "running": False}

    def execute(self, action, page=None, click=0, required_backend=None):
        with self._lock:
            backend = self._backend
            if backend is None:
                return False, "请先选择演示目标（原生 PPT 或 HTML）"
            if required_backend is not None and backend != required_backend:
                return False, "请求与已选择演示目标不一致"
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
