"""Cross-process worker contract tests: mock only, never Office/COM."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
PYTHON = "C:/hongwai-next-tools/python-env/python.exe"


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen([PYTHON, str(ROOT / "scripts/ppt_com_worker.py"), "--mode", "mock"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.cleanup)
        self.seq = 0

    def cleanup(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait(timeout=5)
        for stream in (self.child.stdin, self.child.stdout, self.child.stderr):
            stream.close()

    def rpc(self, op, **params):
        self.seq += 1
        req_id = str(self.seq)
        self.child.stdin.write((json.dumps(dict(id=req_id, op=op, params=params)) + "\n").encode())
        self.child.stdin.flush()
        response = json.loads(self.child.stdout.readline())
        self.assertEqual(response["id"], req_id)
        self.assertEqual(response["status"], "completed", response)
        self.assertTrue(response["ok"])
        return response["observation"]

    def test_deck_commands_and_shutdown(self):
        self.rpc("ping")
        self.assertEqual(self.rpc("bind_deck", deck_id="mock/demo")["bound_deck_id"], "mock/demo")
        self.assertEqual(self.rpc("goto", page=4, click=2)["step"], 2)
        self.assertEqual(self.rpc("next")["page"], 5)
        self.assertEqual(self.rpc("prev")["page"], 4)
        self.rpc("place", x=-1920, y=0, width=1920, height=1080)
        self.assertEqual(self.rpc("status")["page"], 4)
        self.rpc("shutdown")
        self.assertEqual(self.child.wait(timeout=5), 0)
        self.assertEqual(self.child.stdout.read(), b"")

    def test_malformed_and_oversized_frames_recover(self):
        for frame in (b"not-json\n", b"[]\n", b"x" * 65537 + b"\n"):
            self.child.stdin.write(frame)
            self.child.stdin.flush()
            response = json.loads(self.child.stdout.readline())
            self.assertFalse(response["ok"])
            self.assertEqual(response["status"], "failed")
        self.rpc("ping")
        self.rpc("shutdown")
        self.assertEqual(self.child.wait(timeout=5), 0)

    def test_unverified_step_is_unknown_over_rpc(self):
        # Run the real framing loop with an injected backend outcome.
        code = "from scripts import ppt_com_worker as w; w.MockDeck.execute=lambda *a:(False,'step_unverified'); w.main()"
        result = subprocess.run([PYTHON, '-c', code, '--mock'], cwd=ROOT,
            input=b'{"id":"u","op":"goto","params":{"page":2,"click":1}}\n',
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual((response['ok'], response['status'], response['reason']),
                         (False, 'unknown', 'step_unverified'))

    def test_real_manager_fallback_unreadable_is_unknown_over_rpc(self):
        code = """
from tests.unit.test_ppt_manager_binding import BindingTests, canonical_deck_id
from scripts import ppt_com_worker as w
fixture = BindingTests()
fixture.setUp()
fixture.m.bind_deck(canonical_deck_id(fixture.a)[0])
fixture.aw.View.GotoClick.side_effect = RuntimeError('unsupported')
fixture.aw.View.GetClickIndex.side_effect = RuntimeError('unreadable')
w.MockDeck.execute = lambda self, op, params: fixture.m.goto_state(params['page'], params['click'])
w.main()
"""
        result = subprocess.run([PYTHON, '-c', code, '--mock'], cwd=ROOT,
            input=b'{"id":"u","op":"goto","params":{"page":3,"click":2}}\n',
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual((response['ok'], response['status'], response['reason']),
                         (False, 'unknown', 'step_unverified'))

    def test_eof_clean_exit(self):
        self.rpc("ping")
        self.child.stdin.close()
        self.assertEqual(self.child.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main()
