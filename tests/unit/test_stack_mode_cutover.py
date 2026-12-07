"""A4 mock-contract and loopback HTTP tests; no Director or hardware required."""

import ast
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api import routes
from app.control import (
    ActionSource, ControlAuthority, DirectorUnavailable, RemoteDirectorClient,
    RemoteIRAuthorizer, RemotePresentationProxy, RuntimeMode, resolve_runtime_mode,
)
from app.control_access import AccessPolicy, ControlAccessMiddleware
from app.managers.presentation_manager import PresentationManager


ROOT = Path(__file__).resolve().parents[2]
TOKEN = "<recognition_token>"
FENCE = {
    "boot_epoch": "ep-1", "recognition_session_id": "rs-1", "fence_id": "f-1",
    "target_generations": {"program": 2, "layout": 2, "presentation": 2, "ir": 2},
    "issued_at_ms": 100, "expires_at_ms": 5100,
}
OBSERVATION = {
    "backend": "html", "deck_id": "deck-1", "obs_seq": 1,
    "connection_epoch": 1, "page": 1, "step": 0, "connected": True,
}


class MockDirector:
    """Injectable transport that records requests and returns detached fixtures."""

    def __init__(self):
        self.calls = []
        self.receipt = {"action_id": "action-1", "status": "completed", "reason": ""}
        self.observation = deepcopy(OBSERVATION)
        self.unreachable = False
        self.result_error = False

    def __call__(self, req, *, timeout):
        if self.unreachable:
            raise OSError("transport diagnostic must not escape: " + TOKEN)
        path = urlsplit(req.full_url).path
        body = json.loads(req.data) if req.data else None
        self.calls.append((req, timeout, body))
        if path == "/api/control/fence":
            return deepcopy(FENCE)
        if path == "/api/observations/presentation":
            return deepcopy(self.observation)
        if path == "/api/proposals":
            return deepcopy(self.receipt)
        if path.endswith("/result"):
            if self.result_error:
                raise OSError(TOKEN)
            return {"action_id": "action-1", "status": body["outcome"], "reason": body["reason"]}
        if path == "/api/actions/action-1":
            return deepcopy(self.receipt)
        raise AssertionError("unexpected Director request")

    def client(self):
        return RemoteDirectorClient("http://127.0.0.1:35890", TOKEN, transport=self)

    def proposals(self):
        return [body for req, _, body in self.calls if urlsplit(req.full_url).path == "/api/proposals"]

    def reports(self):
        return [body for req, _, body in self.calls if req.full_url.endswith("/result")]


def listen_method(name, **extra):
    tree = ast.parse((ROOT / "app/managers/listen_manager.py").read_text(encoding="utf-8"))
    node = next(n for cls in tree.body if isinstance(cls, ast.ClassDef)
                for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope = {"time": time, "IR_DEBOUNCE_S": 1.0, "logger": logging.getLogger(__name__), **extra}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<listen-a4>", "exec"), scope)
    return scope[name]


class RuntimeModeTests(unittest.TestCase):
    def test_defaults_and_normalized_values(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_runtime_mode(), RuntimeMode.STANDALONE)
        for raw, mode in (("", RuntimeMode.STANDALONE), ("  ", RuntimeMode.STANDALONE),
                          ("standalone", RuntimeMode.STANDALONE), (" STACK ", RuntimeMode.STACK)):
            self.assertIs(resolve_runtime_mode(raw), mode)
        with patch.dict(os.environ, {"HONGWAI_MODE": "stack"}):
            self.assertIs(resolve_runtime_mode(), RuntimeMode.STACK)
            self.assertIs(resolve_runtime_mode(""), RuntimeMode.STANDALONE)

    def test_invalid_mode_fails_startup_without_echoing_input(self):
        for raw in ("production", "stack/standalone", "0", "invalid " + TOKEN):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, "Invalid HONGWAI_MODE") as caught:
                    resolve_runtime_mode(raw)
                self.assertNotIn(TOKEN, str(caught.exception))

    def test_main_stack_wiring_constructs_no_local_executors_and_is_immutable(self):
        # Execute the real initialization statements with inert dependencies,
        # avoiding model imports, background threads and app-level logging setup.
        tree = ast.parse((ROOT / "app/main.py").read_text(encoding="utf-8"))
        first = next(n.lineno for n in tree.body if isinstance(n, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "serial_manager" for t in n.targets))
        last = next(n.end_lineno for n in tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Attribute) and t.attr == "_remote_ir_authorizer"
                            for t in n.targets))
        initialization = [n for n in tree.body if first <= n.lineno <= last]
        resolution = next(n for n in tree.body if isinstance(n, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id == "RUNTIME_MODE" for t in n.targets))
        scope = {"os": os, "RuntimeMode": RuntimeMode, "resolve_runtime_mode": resolve_runtime_mode,
                 "RemoteDirectorClient": RemoteDirectorClient,
                 "RemotePresentationProxy": RemotePresentationProxy,
                 "RemoteIRAuthorizer": RemoteIRAuthorizer}
        forbidden = ["PPTManager", "HtmlPptManager", "ControlAuthority", "PresentationRouter"]
        for name in forbidden:
            scope[name] = Mock(side_effect=AssertionError("stack constructed " + name))
        for name in ("SerialManager", "UserManager", "PromptManager", "IRCodeManager",
                     "VoiceprintManager", "PresentationManager", "ListenManager"):
            scope[name] = Mock(return_value=SimpleNamespace(set_managers=Mock()))
        with patch.dict(os.environ, {"HONGWAI_MODE": "stack", "HONGWAI_RECOGNITION_TOKEN": TOKEN}):
            exec(compile(ast.Module(body=[resolution, *initialization], type_ignores=[]),
                         "<main-initialization>", "exec"), scope)
            os.environ["HONGWAI_MODE"] = "standalone"
            self.assertIs(scope["RUNTIME_MODE"], RuntimeMode.STACK)
        for name in forbidden:
            scope[name].assert_not_called()
        self.assertIsNone(scope["ppt_manager"])
        self.assertIsNone(scope["html_ppt_manager"])
        self.assertIsNone(scope["control_authority"])
        proxy = scope["presentation_router"]
        self.assertIsInstance(proxy, RemotePresentationProxy)
        self.assertIs(scope["presentation_manager"]._presentation_router, proxy)
        self.assertIs(scope["listen_manager"]._presentation_router, proxy)
        self.assertIsNone(scope["listen_manager"]._control_authority)
        self.assertIsInstance(scope["listen_manager"]._remote_ir_authorizer, RemoteIRAuthorizer)
        # Registration must pass the already-resolved value, never re-read env.
        registration = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                            and isinstance(n.func, ast.Name) and n.func.id == "set_managers")
        keyword = next(k.value for k in registration.keywords if k.arg == "runtime_mode")
        self.assertIsInstance(keyword, ast.Name)
        self.assertEqual(keyword.id, "RUNTIME_MODE")


class DirectorClientTests(unittest.TestCase):
    def test_url_token_and_timeout_guards(self):
        for url in ("http://example.com:35890", "https://127.0.0.1:35890",
                    "http://127.0.0.2:35890", "http://[::1]:35890", "http://localhost",
                    "http://localhost:0", "http://localhost:65536", "http://localhost:80/path",
                    "http://localhost:80?token=placeholder", "http://localhost:80#fragment",
                    "http://user:pass@localhost:80", "http://localhost.evil:80"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                RemoteDirectorClient(url, TOKEN)
        for token in (None, "", "   ", "bad\r\nheader"):
            transport = Mock()
            with self.subTest(token=token), self.assertRaises(ValueError):
                RemoteDirectorClient("http://127.0.0.1:35890", token, transport=transport)
            transport.assert_not_called()
        for timeout in (0, -1, 11, float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                RemoteDirectorClient("http://localhost:35890", TOKEN, timeout_s=timeout)

    def test_all_client_methods_use_bearer_header_json_and_bounded_timeout(self):
        director = MockDirector()
        client = director.client()
        self.assertEqual(client.fetch_fence(), FENCE)
        self.assertEqual(client.fetch_presentation_observation(), OBSERVATION)
        client.submit_proposal({"target": "ir", "source": "auto"})
        client.report_action_result("action-1", "completed", observed_state={"sent": True})
        client.get_action_receipt("action-1")
        self.assertEqual(len(director.calls), 5)
        for req, timeout, _ in director.calls:
            self.assertEqual(req.get_header("Authorization"), "Bearer " + TOKEN)
            self.assertEqual(timeout, 2.0)
            self.assertNotIn(TOKEN, req.full_url)
            self.assertIsNone(req.get_header("Cookie"))
        self.assertTrue(director.calls[0][0].full_url.endswith("/api/control/fence?ttl_ms=5000"))
        self.assertEqual(director.reports()[0],
                         {"outcome": "completed", "reason": "", "observed_state": {"sent": True}})
        director.unreachable = True
        with self.assertRaises(DirectorUnavailable) as caught:
            client.fetch_fence()
        self.assertNotIn(TOKEN, str(caught.exception))
        for action_id in ("../escape", "x?token=placeholder", "", "x\r\n"):
            with self.assertRaises(ValueError):
                client.get_action_receipt(action_id)

    def test_real_loopback_http_and_redirects_never_forward_credentials(self):
        captured = []
        redirect = [False]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                captured.append((self.path, self.headers.get("Authorization")))
                if redirect[0]:
                    self.send_response(302)
                    self.send_header("Location", "/credential-leak")
                    self.end_headers()
                    return
                body = json.dumps(OBSERVATION).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = RemoteDirectorClient("http://127.0.0.1:" + str(server.server_port), TOKEN)
            with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}):
                self.assertEqual(client.fetch_presentation_observation(), OBSERVATION)
            redirect[0] = True
            with self.assertRaisesRegex(DirectorUnavailable, "director_http_302"):
                client.fetch_presentation_observation()
            self.assertEqual(len(captured), 2)
            self.assertTrue(all(path == "/api/observations/presentation" for path, _ in captured))
            self.assertTrue(all(auth == "Bearer " + TOKEN for _, auth in captured))
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_invalid_json_shape_fails_closed(self):
        client = RemoteDirectorClient("http://localhost:35890", TOKEN,
                                      transport=lambda req, timeout: ["invalid"])
        with self.assertRaises(DirectorUnavailable):
            client.fetch_fence()


class StackRouteTests(unittest.TestCase):
    def setUp(self):
        self.locals = {name: Mock() for name in
                       ("ppt", "html_ppt", "presentation_router", "control_authority", "presentation", "listen", "ir_code")}
        context = patch.dict(routes._managers, {**self.locals, "runtime_mode": RuntimeMode.STACK}, clear=True)
        context.start()
        self.addCleanup(context.stop)
        app = FastAPI()
        app.include_router(routes.router)
        policy = AccessPolicy(["http://testserver"])
        policy.initialize("<operator_token_placeholder_for_tests_only>")
        app.add_middleware(ControlAccessMiddleware, policy=policy)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer <operator_token_placeholder_for_tests_only>"}

    def test_stack_ppt_binding_sqlite_crud_without_com(self):
        import tempfile
        from app import storage
        storage.close_all_connections()
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            with patch.object(storage, 'DB_PATH', str(Path(directory) / 'test.db')):
                storage.init_db()
                storage.add_user('r2_user')
                routes._managers['ppt'] = None
                try:
                    for method, path, body in (
                        ('POST', '/api/add_ppt_binding', dict(username='r2_user', prompt='hello', page_number=3, click=2)),
                        ('GET', '/api/ppt_bindings/r2_user', None),
                        ('GET', '/api/all_ppt_bindings', None),
                        ('POST', '/api/delete_ppt_binding', dict(username='r2_user', prompt='hello'))):
                        response = self.client.request(method, path, json=body, headers=self.headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        if method == 'GET': self.assertEqual(response.json()['bindings'][0]['click'], 2)
                finally:
                    storage.close_all_connections()
        self.assertEqual(self.locals['ppt'].mock_calls, [])

    def test_every_guarded_route_returns_503_with_zero_local_calls(self):
        cases = [
            ("GET", "/api/control/status", None),
            ("POST", "/api/control/arm", None),
            ("POST", "/api/control/disarm", None),
            ("POST", "/api/control/lock", {"target": "ir"}),
            ("POST", "/api/control/resume", {"target": "presentation"}),
            ("POST", "/api/ppt/next_step", None),
            ("POST", "/api/ppt/prev_step", None),
            ("POST", "/api/ppt/jump", {"page": 2}),
            ("POST", "/api/html_ppt/goto", {"page": 2, "click": 0}),
            ("POST", "/api/html_ppt/step", {"direction": 1}),
            ("POST", "/api/html_ppt/bind_deck", {"deck_id": "deck-1"}),
            ("GET", "/api/html_ppt/status", None),
            ("GET", "/api/presentation/target", None),
            ("POST", "/api/presentation/target", {"backend": "html"}),
            ("POST", "/api/presentation/confirm_near_miss", None),
            ("POST", "/api/test_ppt_jump", {"username": "speaker", "prompt": "lights", "page": 2}),
            ("POST", "/api/test_ir", {"ir_code": "AA BB"}),
        ]
        for method, path, data in cases:
            with self.subTest(path=path, method=method):
                result = self.client.request(method, path, json=data, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.text)
                self.assertEqual(result.json()["detail"],
                                 "Stack mode active: use Director for manual/control/presentation operations")
        for manager in self.locals.values():
            self.assertEqual(manager.mock_calls, [])

    def test_bridge_closes_4503_without_attaching_or_accepting_commands(self):
        with self.assertRaises(WebSocketDisconnect) as caught:
            with self.client.websocket_connect("/ws/ppt_bridge", headers=self.headers):
                self.fail("stack bridge must not accept a local deck")
        self.assertEqual(caught.exception.code, 4503)
        self.assertEqual(self.locals["html_ppt"].mock_calls, [])

    def test_registration_clears_stale_authority_and_records_mode(self):
        routes.set_managers(None, None, None, None, None, None, None,
                            presentation_router=RemotePresentationProxy(MockDirector().client()),
                            runtime_mode=RuntimeMode.STACK)
        self.assertNotIn("control_authority", routes._managers)
        self.assertNotIn("html_ppt", routes._managers)
        self.assertIs(routes._managers["runtime_mode"], RuntimeMode.STACK)
        routes.set_managers(None, None, None, None, None, None, None)
        routes._require_standalone()  # default legacy registration stays compatible


class FrozenFenceContractTests(unittest.TestCase):
    def test_missing_or_partial_never_fetches_for_both_targets(self):
        client = Mock()
        proxy, ir = RemotePresentationProxy(client), RemoteIRAuthorizer(client)
        for fields in ({}, dict(boot_epoch='old'), dict(fence=FENCE, expected_generation=None)):
            if 'fence' in fields:
                fields = dict(fence={k: v for k, v in FENCE.items() if k != 'recognition_session_id'})
            self.assertEqual(proxy.execute('goto', 2, require_frozen_fence=True, **fields),
                             (False, 'missing_frozen_fence'))
            self.assertEqual(ir.request_grant('AA', 'go', require_frozen_fence=True, **fields),
                             (False, {'reason': 'missing_frozen_fence'}))
        client.fetch_fence.assert_not_called()
        client.submit_proposal.assert_not_called()

    def test_snapshot_and_real_age_without_execution_fetch(self):
        director = MockDirector()
        client = director.client()
        with patch('app.control.director_client.time.monotonic', return_value=10):
            fence = client.capture_fence_snapshot()
        self.assertEqual(fence['captured_at'], 10)
        director.calls.clear()
        with patch('app.control.director_client.time.monotonic', return_value=11.25):
            self.assertTrue(RemotePresentationProxy(client).execute('goto', 2, fence=fence,
                capture_ended_at=10, require_frozen_fence=True)[0])
            director.receipt.update(status='executing', action_id='ir-1')
            self.assertTrue(RemoteIRAuthorizer(client).request_grant('AA', 'go', fence=fence,
                capture_ended_at=10, require_frozen_fence=True)[0])
        self.assertEqual(len(director.calls), 2)
        self.assertTrue(all(p['capture_age_ms'] == 1250 for p in director.proposals()))
        director.unreachable = True
        self.assertIsNone(client.capture_fence_snapshot())


class RemotePresentationTests(unittest.TestCase):
    def setUp(self):
        context = patch('app.storage.get_tv3_speaker_gate', return_value=False)
        context.start()
        self.addCleanup(context.stop)
        self.director = MockDirector()
        self.proxy = RemotePresentationProxy(self.director.client())

    def test_status_maps_observation_and_drops_stale_backend_when_unreachable(self):
        self.assertEqual(self.proxy.selected_backend, "html")
        status = self.proxy.get_status(probe_native=False)
        self.assertEqual((status["current_slide"], status["click_index"], status["running"]), (1, 0, True))
        self.director.unreachable = True
        self.assertIsNone(self.proxy.selected_backend)
        self.assertEqual(self.proxy.get_status(),
                         {"backend": None, "running": False, "director_unreachable": True})

    def test_completed_is_the_only_success_and_proposal_is_strict_auto(self):
        for status in ("completed", "accepted", "executing", "unknown", "failed", "rejected"):
            with self.subTest(status=status):
                self.director.receipt.update(status=status, reason="test_reason")
                ok, message = self.proxy.execute("goto", 2, 1, utterance_id="utterance-1", evidence_id="e-1")
                self.assertIs(ok, status == "completed")
                self.assertEqual(message, "test_reason")
                proposal = self.director.proposals()[-1]
                self.assertEqual(proposal["target"], "presentation")
                self.assertEqual(proposal["source"], "auto")
                self.assertEqual(proposal["desired_state"], {"page": 2, "click": 1})
                for key in ("boot_epoch", "recognition_session_id", "fence_id"):
                    self.assertEqual(proposal[key], FENCE[key])
                self.assertEqual(proposal["expected_generation"], 2)
                self.assertEqual(proposal["utterance_id"], "utterance-1")
        self.director.unreachable = True
        self.assertFalse(self.proxy.execute("next")[0])

    def test_manual_rejected_without_any_network_request(self):
        for source in ("manual", ActionSource.MANUAL):
            self.assertEqual(self.proxy.execute("next", source=source),
                             (False, "stack 模式下手动操作请通过 Director 执行"))
        self.assertEqual(self.director.calls, [])

    def test_supplied_fence_is_preserved_and_backend_mismatch_never_submits(self):
        self.assertTrue(self.proxy.execute("prev", boot_epoch="ep-old", recognition_session_id="rs-old",
                                           fence_id="f-old", expected_generation=0)[0])
        self.assertEqual(len(self.director.calls), 1)
        self.assertEqual(self.director.proposals()[0]["boot_epoch"], "ep-old")
        self.assertEqual(self.director.proposals()[0]["expected_generation"], 0)
        self.director.calls.clear()
        self.assertFalse(self.proxy.execute("next", required_backend="native")[0])
        self.assertEqual(self.director.proposals(), [])

    def test_listen_timeline_only_commits_confirmed_completion(self):
        for status in ("accepted", "executing", "unknown", "failed", "rejected", "completed"):
            with self.subTest(status=status):
                self.director.receipt["status"] = status
                presentation = PresentationManager()
                presentation._active = True
                presentation._deck_page = 1
                presentation._merged = [{"anchor": "alpha", "page": 2, "click": 0, "username": "role"}]
                listen = SimpleNamespace(_presentation_manager=presentation,
                                         _presentation_router=self.proxy, log=Mock(), add_emit_log=Mock())
                listen._capture_action_fields = lambda meta, target: listen_method("_capture_action_fields")(listen, meta, target)
                listen._ppt_goto = lambda *a, **kw: listen_method("_ppt_goto")(listen, *a, **kw)
                segment = presentation.handle_live_text("alpha", commit=False)
                self.assertIsNotNone(segment)
                listen_method("_handle_live_anchor")(listen, (segment, {"utterance_id": "u-1", "fence": deepcopy(FENCE), "capture_ended_at": time.monotonic()}))
                self.assertEqual(presentation._progress, 0 if status == "completed" else -1)
        self.assertEqual(self.director.proposals()[-1]["source"], "auto")

    def test_ppt_goto_passes_supplied_fences_without_legacy_seconds_fields(self):
        listen = SimpleNamespace(_presentation_router=self.proxy)
        self.assertTrue(listen_method("_ppt_goto")(
            listen, 2, utterance_id="u-1", boot_epoch="ep-1", recognition_session_id="rs-1",
            fence_id="f-1", expected_generation=2, capture_age_ms=4, ttl_ms=1000)[0])
        proposal = self.director.proposals()[-1]
        self.assertEqual(proposal["capture_age_ms"], 4)
        self.assertNotIn("issued_monotonic", proposal)


class RemoteIRTests(unittest.TestCase):
    def setUp(self):
        self.director = MockDirector()
        self.director.receipt = {"action_id": "action-1", "status": "executing", "reason": "", "max_send_ms": 500}
        self.authorizer = RemoteIRAuthorizer(self.director.client())
        self.serial = Mock()
        self.serial.get_status.return_value = {"is_bound": True}
        self.serial.send_hex.return_value = (True, "sent")
        self.listen = SimpleNamespace(
            _remote_ir_authorizer=self.authorizer, _control_authority=ControlAuthority(),
            _ir_manager=Mock(), _serial_manager=self.serial,
            _ir_last_fire={}, _process_lock=threading.Lock(), log=Mock(), add_emit_log=Mock())
        self.listen._ir_manager.get_codes.return_value = {"lights": "AA BB"}

    def send(self, **scope):
        self.listen._capture_action_fields = lambda meta, target: listen_method("_capture_action_fields")(self.listen, meta, target)
        return listen_method("_fire_ir_for_prompt", **scope)(self.listen, "speaker", "lights",
            capture_meta={"fence": deepcopy(FENCE), "capture_ended_at": time.monotonic()})

    def test_unreachable_or_disarmed_does_not_send_or_consume_debounce(self):
        self.director.unreachable = True
        self.assertFalse(self.send()["success"])
        self.director.unreachable = False
        self.director.receipt.update(status="rejected", reason="disarmed")
        self.assertEqual(self.send()["error"], "disarmed")
        self.serial.send_hex.assert_not_called()
        self.assertEqual(self.listen._ir_last_fire, {})
        self.director.receipt.update(status="executing", reason="")
        self.assertTrue(self.send()["success"])
        self.serial.send_hex.assert_called_once_with("AA BB")
        self.assertEqual(self.director.reports()[-1]["outcome"], "completed")

    def test_only_executing_with_action_id_grants_ir(self):
        for status in ("accepted", "completed", "unknown", "failed", "rejected"):
            self.director.receipt["status"] = status
            self.assertFalse(self.send()["success"])
        self.director.receipt = {"status": "executing"}
        self.assertFalse(self.send()["success"])
        self.serial.send_hex.assert_not_called()
        self.assertEqual(self.listen._ir_last_fire, {})

    def test_remote_authorization_precedes_local_authority_and_sends_once(self):
        self.assertFalse(self.listen._control_authority.armed)
        self.assertTrue(self.send()["success"])
        self.assertTrue(self.send()["debounced"])
        self.serial.send_hex.assert_called_once()
        proposal = self.director.proposals()[0]
        self.assertEqual((proposal["target"], proposal["source"], proposal["action_kind"]),
                         ("ir", "auto", "send_ir"))
        self.assertEqual(proposal["desired_state"], {"ir_code": "AA BB", "prompt": "lights"})
        self.assertEqual(self.listen._control_authority.snapshot()["receipts"], [])

    def test_zero_send_window_never_sends_and_reports_failed(self):
        self.director.receipt["max_send_ms"] = 0
        self.assertEqual(self.send()["error"], "send_window_expired")
        self.serial.send_hex.assert_not_called()
        self.assertEqual(self.listen._ir_last_fire, {})
        self.assertEqual(self.director.reports()[-1],
                         {"outcome": "failed", "reason": "send_window_expired", "observed_state": None})

    def test_window_is_rechecked_after_grant_and_immediately_before_send(self):
        self.listen._remote_ir_authorizer = Mock()
        self.listen._remote_ir_authorizer.request_grant.return_value = (
            True, {"action_id": "action-1", "status": "executing", "max_send_ms": 10})
        # Start=0, initial post-grant check=0; scheduler delay before physical send=20ms.
        fake_time = SimpleNamespace(time=lambda: 100, monotonic=Mock(side_effect=[0, 0, .020]))
        self.assertEqual(self.send(time=fake_time)["error"], "send_window_expired")
        self.serial.send_hex.assert_not_called()
        self.listen._remote_ir_authorizer.report_result.assert_called_once_with(
            "action-1", "failed", "send_window_expired")

    def test_transport_delay_consumes_authorizer_window(self):
        fake_client = Mock()
        fake_client.fetch_fence.return_value = deepcopy(FENCE)
        fake_client.submit_proposal.return_value = deepcopy(self.director.receipt)
        authorizer = RemoteIRAuthorizer(fake_client)
        with patch("app.control.director_client.time.monotonic", return_value=1.0):
            granted, receipt = authorizer.request_grant("AA", "lights")
        self.assertTrue(granted)
        self.assertEqual(receipt["_send_deadline_monotonic"], 1.5)

    def test_serial_failure_partial_timeout_and_exception_are_reported(self):
        for reply, outcome in (((False, "invalid hex"), "failed"),
                               ((False, "partial write"), "unknown"),
                               ((False, "delivery unknown"), "unknown"),
                               ((False, "Write timed out"), "unknown"),
                               (TimeoutError("stalled"), "unknown")):
            with self.subTest(reply=str(reply)):
                self.listen._ir_last_fire.clear()
                self.serial.send_hex.reset_mock()
                self.serial.send_hex.side_effect = reply if isinstance(reply, Exception) else None
                if not isinstance(reply, Exception):
                    self.serial.send_hex.return_value = reply
                self.assertFalse(self.send()["success"])
                self.serial.send_hex.assert_called_once()
                self.assertEqual(self.director.reports()[-1]["outcome"], outcome)

    def test_result_reporting_failure_never_raises_or_retries_serial(self):
        self.director.result_error = True
        self.assertTrue(self.send()["success"])
        self.serial.send_hex.assert_called_once()
        self.assertFalse(self.authorizer.report_result("action-1", "completed"))


if __name__ == "__main__":
    unittest.main()
