"""Recognition-side Director adapter. No local execution or network retries.

The injectable transport takes (urllib Request, *, timeout) and returns a JSON
object. The default transport disables proxies and redirects so credentials can
only reach the configured loopback endpoint. Errors never contain request headers,
response bodies, credentials or underlying transport exception text.
"""

from copy import deepcopy
from enum import Enum
import json
import math
import os
import re
import time
from typing import Optional
from urllib import error, parse, request
from uuid import uuid4


class RuntimeMode(str, Enum):
    STANDALONE = "standalone"
    STACK = "stack"


def resolve_runtime_mode(raw: Optional[str] = None) -> RuntimeMode:
    value = os.environ.get("HONGWAI_MODE", "") if raw is None else raw
    normalized = value.strip().lower()
    if not normalized:
        return RuntimeMode.STANDALONE
    try:
        return RuntimeMode(normalized)
    except ValueError:
        raise ValueError("Invalid HONGWAI_MODE: expected standalone or stack") from None


class DirectorUnavailable(RuntimeError):
    """Sanitized transport/response failure; callers must fail closed."""


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RemoteDirectorClient:
    MAX_RESPONSE_BYTES = 1024 * 1024

    def __init__(self, base_url: str, token: Optional[str], *, timeout_s: float = 2.0,
                 transport=None):
        match = re.fullmatch(r"http://(127\.0\.0\.1|localhost):([0-9]{1,5})/?", base_url)
        if match is None or not 1 <= int(match[2]) <= 65535:
            raise ValueError("Director URL must be http://127.0.0.1:<port> or http://localhost:<port>")
        if not isinstance(token, str) or not token.strip() or any(c in token for c in "\r\n"):
            raise ValueError("Director recognition credential required")
        if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or not 0 < timeout_s <= 10:
            raise ValueError("Director timeout must be greater than zero and at most 10 seconds")
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._token = token
        self._transport = transport or self._http_transport

    def _http_transport(self, req, *, timeout):
        opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=timeout) as response:
            body = response.read(self.MAX_RESPONSE_BYTES + 1)
            if len(body) > self.MAX_RESPONSE_BYTES:
                raise DirectorUnavailable("director_response_too_large")
            return json.loads(body.decode("utf-8"))

    def _request(self, method, path, payload=None):
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        try:
            data = None
            if payload is not None:
                data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = request.Request(self.base_url + path, data=data, headers=headers, method=method)
            result = self._transport(req, timeout=self.timeout_s)
            if not isinstance(result, dict):
                raise DirectorUnavailable("director_invalid_response")
            return deepcopy(result)
        except error.HTTPError as exc:
            # Never follow even loopback redirects; never echo the error body.
            code = exc.code
            exc.close()
            raise DirectorUnavailable("director_http_" + str(code)) from None
        except DirectorUnavailable:
            raise
        except Exception:
            raise DirectorUnavailable("director_unreachable") from None

    @staticmethod
    def _action_path(action_id):
        if not isinstance(action_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", action_id):
            raise ValueError("Invalid action identifier")
        return "/api/actions/" + parse.quote(action_id, safe="")

    def fetch_fence(self, ttl_ms=5000):
        if type(ttl_ms) is not int or ttl_ms <= 0:
            raise ValueError("Invalid fence TTL")
        return self._request("GET", "/api/control/fence?" + parse.urlencode({"ttl_ms": ttl_ms}))

    def wait_for_control_change(self, fence):
        """Long poll the authenticated loopback port. Never renew captured evidence."""
        keys = ("boot_epoch", "recognition_session_id", "target_generations")
        current = {k: fence[k] for k in keys}
        observed = self._request("POST", "/api/control/watch", current)
        if (not isinstance(observed.get("boot_epoch"), str)
                or not isinstance(observed.get("recognition_session_id"), str)
                or not isinstance(observed.get("target_generations"), dict)
                or set(observed["target_generations"]) != set(current["target_generations"])
                or any(type(g) is not int or g < 0 for g in observed["target_generations"].values())):
            raise DirectorUnavailable("director_invalid_observation")
        return observed if observed != current else None

    def capture_fence_snapshot(self, ttl_ms=5000):
        captured_at = time.monotonic()
        try:
            return {**self.fetch_fence(ttl_ms=ttl_ms), "captured_at": captured_at}
        except Exception:
            return None

    def fetch_presentation_observation(self):
        return self._request("GET", "/api/observations/presentation")

    def submit_proposal(self, proposal: dict):
        return self._request("POST", "/api/proposals", proposal)

    def report_action_result(self, action_id: str, outcome: str, reason: str = "",
                             observed_state: Optional[dict] = None):
        if outcome not in ("completed", "failed", "unknown"):
            raise ValueError("Invalid result outcome")
        # The authenticated credential identifies reporter_session_id server-side.
        return self._request("POST", self._action_path(action_id) + "/result",
                             {"outcome": outcome, "reason": reason, "observed_state": observed_state})

    def get_action_receipt(self, action_id: str):
        return self._request("GET", self._action_path(action_id))


def _fence_fields(client, target, ttl_ms, supplied=None, require_frozen_fence=False):
    fields = dict(supplied or {})
    if any(fields.get(k) is None for k in
           ("boot_epoch", "recognition_session_id", "fence_id", "expected_generation")):
        if require_frozen_fence:
            raise DirectorUnavailable("missing_frozen_fence")
        fence = client.fetch_fence(ttl_ms=ttl_ms)
        values = {k: fence[k] for k in ("boot_epoch", "recognition_session_id", "fence_id")}
        values["expected_generation"] = fence["target_generations"][target]
        for key, value in values.items():
            if fields.get(key) is None:
                fields[key] = value
    for key in ("boot_epoch", "recognition_session_id", "fence_id"):
        if not isinstance(fields[key], str) or not fields[key]:
            raise DirectorUnavailable("director_invalid_fence")
    if type(fields["expected_generation"]) is not int or fields["expected_generation"] < 0:
        raise DirectorUnavailable("director_invalid_fence")
    return fields


def _capture_age(ended_at, age):
    return max(0, int(round((time.monotonic() - ended_at) * 1000))) if ended_at is not None else age


def _snapshot_fields(fence, target):
    if not isinstance(fence, dict):
        return {}
    fields = {k: fence[k] for k in ("boot_epoch", "recognition_session_id", "fence_id") if k in fence}
    fields['expected_generation'] = fence.get('target_generations', {}).get(target, fence.get('expected_generation'))
    return fields


class RemotePresentationProxy:
    is_remote = True
    authority = None

    def __init__(self, client: RemoteDirectorClient):
        self.client = client
        self._last_receipt = None

    @property
    def selected_backend(self):
        return self.get_status()["backend"]

    def get_status(self, probe_native=True):
        try:
            observation = self.client.fetch_presentation_observation()
            backend = observation.get("backend")
            if backend not in (None, "native", "html") or type(observation.get("connected")) is not bool:
                raise DirectorUnavailable("director_invalid_observation")
            running = bool(backend and observation["connected"])
            return {**observation, "backend": backend, "running": running,
                    "current_slide": observation.get("page"),
                    "click_index": observation.get("step"),
                    "presentation_count": int(running), "director_unreachable": False}
        except Exception:
            return {"backend": None, "running": False, "director_unreachable": True}

    def execute(self, action, page=None, click=0, required_backend=None, *, source="auto",
                utterance_id=None, evidence_id=None, boot_epoch=None,
                recognition_session_id=None, fence_id=None, expected_generation=None,
                capture_age_ms=0, ttl_ms=3000, fence=None, capture_ended_at=None,
                require_frozen_fence=False):
        if str(getattr(source, "value", source)).lower() != "auto":
            return False, "stack 模式下手动操作请通过 Director 执行"
        if action not in ("goto", "next", "prev"):
            return False, "invalid_action"
        try:
            supplied = _snapshot_fields(fence, "presentation")
            supplied.update({k: v for k, v in dict(boot_epoch=boot_epoch, recognition_session_id=recognition_session_id, fence_id=fence_id, expected_generation=expected_generation).items() if v is not None})
            fields = _fence_fields(self.client, "presentation", ttl_ms, supplied, require_frozen_fence)
            capture_age_ms = _capture_age(capture_ended_at, capture_age_ms)
            if required_backend is not None:
                status = self.get_status()
                if status["backend"] != required_backend or not status["running"]:
                    return False, "presentation_backend_mismatch"
            proposal = {"request_id": uuid4().hex, "target": "presentation", "source": "auto",
                        "action_kind": action,
                        "desired_state": {"page": page, "click": click} if action == "goto" else {},
                        "utterance_id": utterance_id, "evidence_id": evidence_id,
                        "ttl_ms": ttl_ms, "capture_age_ms": capture_age_ms, **fields}
            receipt = self.client.submit_proposal(proposal)
            self._last_receipt = deepcopy(receipt)
            status = receipt.get("status")
            reason = receipt.get("reason") or status or "director_invalid_receipt"
            return status == "completed", reason
        except DirectorUnavailable as exc:
            return False, "missing_frozen_fence" if str(exc) == "missing_frozen_fence" else "director_unreachable"
        except Exception:
            return False, "director_unreachable"


class RemoteIRAuthorizer:
    def __init__(self, client: RemoteDirectorClient):
        self.client = client

    def request_grant(self, ir_code: str, prompt: str, *, ttl_ms: int = 3000,
                      capture_age_ms: int = 0, fence=None, boot_epoch=None, recognition_session_id=None,
                      fence_id=None, expected_generation=None, capture_ended_at=None,
                      require_frozen_fence=False) -> tuple[bool, dict]:
        started = time.monotonic()
        try:
            supplied = _snapshot_fields(fence, "ir")
            supplied.update({k: v for k, v in dict(boot_epoch=boot_epoch, recognition_session_id=recognition_session_id, fence_id=fence_id, expected_generation=expected_generation).items() if v is not None})
            fields = _fence_fields(self.client, "ir", ttl_ms, supplied, require_frozen_fence)
            capture_age_ms = _capture_age(capture_ended_at, capture_age_ms)
            identifier = uuid4().hex
            receipt = self.client.submit_proposal({
                "request_id": identifier, "utterance_id": identifier,
                "target": "ir", "source": "auto", "action_kind": "send_ir",
                "desired_state": {"ir_code": ir_code, "prompt": prompt},
                "ttl_ms": ttl_ms, "capture_age_ms": capture_age_ms, **fields})
            if receipt.get("status") != "executing" or not isinstance(receipt.get("action_id"), str) or not receipt["action_id"]:
                return False, receipt
            window = receipt.get("max_send_ms", ttl_ms)
            if type(window) is not int or window < 0:
                self.report_result(receipt["action_id"], "failed", "invalid_send_window")
                return False, {"reason": "invalid_send_window"}
            # Conservative local bound: network time also consumes the send window.
            receipt["_send_deadline_monotonic"] = started + min(window, ttl_ms) / 1000
            return True, receipt
        except DirectorUnavailable as exc:
            return False, {"reason": "missing_frozen_fence" if str(exc) == "missing_frozen_fence" else "director_unreachable"}
        except Exception:
            return False, {"reason": "director_unreachable"}

    def report_result(self, action_id: str, outcome: str, reason: str = "") -> bool:
        try:
            receipt = self.client.report_action_result(action_id, outcome, reason)
            return receipt.get("status") == outcome
        except Exception:
            return False
