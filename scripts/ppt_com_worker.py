"""Persistent, single-threaded STA presentation RPC worker. Stdout is protocol only."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

MAX_LINE = 65536


class MockDeck:
    def __init__(self):
        self.state = dict(deck_id=None, bound_deck_id=None, page=None, step=0,
                          total_pages=20, running=True)

    def observation(self):
        return dict(self.state)

    def execute(self, op, p):
        if op == "crash":
            os._exit(17)
        delay = p.get("delay_ms", 0)
        if not isinstance(delay, (int, float)) or not 0 <= delay <= 60000:
            raise ValueError("invalid_delay")
        time.sleep(delay / 1000)
        if op == "bind_deck":
            deck = p.get("deck_id")
            if not isinstance(deck, str) or not deck:
                raise ValueError("invalid_deck_id")
            self.state.update(deck_id=deck, bound_deck_id=deck, page=1, step=0)
        elif op in ("goto", "next", "prev", "place"):
            if self.state["bound_deck_id"] is None:
                raise ValueError("deck_unbound")
            if op == "place":
                rectangle(p)
            else:
                page = p.get("page") if op == "goto" else self.state["page"] + (1 if op == "next" else -1)
                step = p.get("step", p.get("click", 0)) if op == "goto" else 0
                if type(page) is not int or not 1 <= page <= self.state["total_pages"]:
                    raise ValueError("page_out_of_range")
                if type(step) is not int or step < 0:
                    raise ValueError("invalid_step")
                self.state.update(page=page, step=step)
        elif op not in ("ping", "status", "shutdown"):
            raise ValueError("unknown_op")
        return True, ""


def rectangle(p):
    values = [p[k] for k in ("x", "y", "width", "height")]
    dpi = p.get("dpi", 96)
    if any(type(v) is not int for v in values + [dpi]) or min(values[2:] + [dpi]) <= 0:
        raise ValueError("invalid_rectangle_or_dpi")
    return values, dpi


class LiveDeck:
    def __init__(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.managers.ppt_manager import PPTManager
        self.manager = PPTManager()

    def observation(self):
        s = self.manager.get_status()
        return dict(deck_id=s.get("deck_id"), bound_deck_id=s.get("bound_deck_id"),
                    page=s.get("current_slide"), step=s.get("click_index"),
                    total_pages=s.get("total_slides"), running=s.get("running", False))

    def execute(self, op, p):
        if op in ("ping", "status", "shutdown"):
            return True, ""
        if op == "bind_deck":
            if not isinstance(p.get("deck_id"), str) or not p["deck_id"]:
                raise ValueError("invalid_deck_id")
            self.manager.bind_deck(p["deck_id"])
            return True, ""
        if op == "goto":
            return self.manager.goto_state(p["page"], p.get("step", p.get("click", 0)))
        if op in ("next", "prev"):
            return (self.manager.next_step if op == "next" else self.manager.prev_step)()
        if op == "place":
            values, dpi = rectangle(p)
            return self.manager.place_slideshow_on_rect(*values, dpi=dpi)
        raise ValueError("unknown_op")


def wait_for_input(com):
    """Poll the inherited Windows pipe while servicing STA callbacks on this thread."""
    if com is None or os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    import msvcrt
    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    while True:
        pump = getattr(com, "PumpWaitingMessages", None)
        if pump:
            pump()
        available = wintypes.DWORD()
        if not peek(handle, None, 0, None, ctypes.byref(available), None) or available.value:
            return
        time.sleep(0.01)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("live", "mock"), default="live")
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    sys.stdin = open(sys.stdin.fileno(), "rb", buffering=0, closefd=False)
    protocol = sys.stdout
    # Redirect third-party imports and incidental prints away from the RPC pipe.
    sys.stdout = sys.stderr
    com = None
    original_initialize = None
    backend = None
    try:
        if args.mode == "live" and not args.mock:
            import pythoncom as com
            com.CoInitialize()
            # PPTManager was written for thread-pool callers and calls CoInitialize
            # on every lookup. This isolated interpreter owns one STA lifetime.
            original_initialize = com.CoInitialize
            com.CoInitialize = lambda: None
            backend = LiveDeck()
        else:
            backend = MockDeck()
        while True:
            if com is not None:
                pump = getattr(com, "PumpWaitingMessages", None)
                if pump:
                    pump()
            wait_for_input(com)
            line = sys.stdin.readline(MAX_LINE + 1)
            if not line:
                break
            req_id, op = None, None
            observation = dict(deck_id=None, bound_deck_id=None, page=None, step=None,
                               total_pages=None, running=False)
            status, reason = "failed", "invalid_request"
            try:
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    # Drain the oversized frame without allocating it.
                    while line and not line.endswith(b"\n"):
                        line = sys.stdin.readline(MAX_LINE + 1)
                    raise ValueError("line_too_large")
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("invalid_request")
                req_id = request.get("id")
                op = request.get("op")
                params = request.get("params", {})
                if not isinstance(req_id, str) or not isinstance(op, str) or not isinstance(params, dict):
                    op = None
                    raise ValueError("invalid_request")
                ok, reason = backend.execute(op, params)
                status = "completed" if ok else "unknown" if reason == "step_unverified" else "failed"
            except (ValueError, KeyError, TypeError) as exc:
                reason = str(exc)[:256]
            except Exception as exc:
                print(f"worker command exception: {exc}", file=sys.stderr)
                status, reason = "unknown", "com_worker_exception"
            try:
                observation = backend.observation()
            except Exception as exc:
                print(f"worker observation exception: {exc}", file=sys.stderr)
                status, reason = "unknown", "observation_unavailable"
            response = dict(id=req_id, ok=status == "completed", status=status,
                            reason=reason, observation=observation)
            encoded = json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n"
            if len(encoded.encode()) > MAX_LINE:
                response.update(id=None, ok=False, status="failed", reason="response_too_large", observation={})
                encoded = json.dumps(response) + "\n"
            protocol.write(encoded)
            protocol.flush()
            if op == "shutdown" and status == "completed":
                break
    finally:
        if com is not None:
            if backend is not None:
                backend.manager._com_cache.clear()
                backend = None
            if original_initialize is not None:
                com.CoInitialize = original_initialize
            com.CoUninitialize()


if __name__ == "__main__":
    main()
