import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from app import vad_fsmn
from app.config import FSMN_VAD_MODEL_DIR
from app.managers.asr_engine import ASREngine
from app.managers.listen_manager import ListenManager


class FsmnVadDeviceTests(unittest.TestCase):
    def test_live_endpointing_loads_one_shared_cpu_model(self):
        loader = Mock()
        with (patch.dict(sys.modules, {"funasr": SimpleNamespace(AutoModel=loader)}),
              patch.object(vad_fsmn, "_shared_model", None)):
            vad_fsmn.FsmnVadStream().load()
            vad_fsmn.FsmnVadStream().load()
        loader.assert_called_once_with(model=FSMN_VAD_MODEL_DIR, device="cpu", disable_update=True,
                                      disable_pbar=True, log_level="ERROR")


class SenseVoiceLatencyTests(unittest.TestCase):
    def test_explicit_model_can_start_without_the_runtime_database(self):
        with (patch("app.managers.asr_engine._init_imports"),
              patch.object(ASREngine, "_check_gpu_support", return_value={}),
              patch("app.storage.get_setting") as setting):
            engine = ASREngine(model_id="sensevoice-int8")
        self.assertEqual(engine.current_model, "sensevoice-int8")
        setting.assert_not_called()

    def engine(self):
        engine = ASREngine.__new__(ASREngine)
        engine._model_lock = threading.Lock()
        engine.current_model = "sensevoice"
        engine._model_loaded = {"sensevoice": True}
        engine._sensevoice_loaded_at = None
        engine._sensevoice_last_completed_at = None
        engine._gpu_available = {"onnx_provider": "CUDAExecutionProvider"}
        engine.asr_frontend = Mock()
        engine.asr_frontend.get_features.return_value = np.zeros((24, 560), dtype=np.float32)
        engine.asr_model = Mock(return_value="自检完成")
        return engine

    def transcribe(self, engine, encoder_seconds, seconds=1):
        waveform = np.zeros(16000 * seconds, dtype=np.float32)
        with patch("app.managers.asr_engine.time.perf_counter",
                   side_effect=[0., 0., 0., .002, .002 + encoder_seconds]):
            return engine.transcribe(None, waveform)

    def test_slow_frontend_reports_phases(self):
        engine = self.engine()
        engine._sensevoice_loaded_at = 10.
        engine._sensevoice_last_completed_at = 40.
        audio = np.zeros(20800, dtype=np.float32)
        with (patch("app.managers.asr_engine.time.perf_counter",
                    side_effect=[50., 50.03, 50.04, 50.16, 50.21]),
              self.assertLogs("app.managers.asr_engine", level="INFO") as capture):
            self.assertEqual(engine.transcribe(None, audio), "自检完成")
        self.assertEqual(len(capture.output), 1)
        line = capture.output[0]
        for field in ("model=sensevoice", "provider=CUDAExecutionProvider", "session_age_s=40.21",
                      "idle_s=10.03", "audio_s=1.300", "frames=24", "lock_ms=30.0",
                      "prepare_ms=10.0", "frontend_ms=120.0", "encoder_decode_ms=50.0", "total_ms=210.0"):
            self.assertIn(field, line)
        self.assertNotIn("自检完成", line)

    def test_executor_logs_a_delayed_result_even_if_the_inference_is_fast(self):
        listen = ListenManager.__new__(ListenManager)
        listen._transcribe = Mock(return_value="自检完成")
        with (patch("app.managers.listen_manager.time.perf_counter", side_effect=[1.072, 1.117]),
              self.assertLogs("app.managers.listen_manager", level="INFO") as capture):
            text, elapsed = listen._asr_job(None, None, submitted_at=1.)
        self.assertEqual(text, "自检完成")
        self.assertAlmostEqual(elapsed, 45.)
        self.assertIn("queue_ms=72.0 inference_ms=45.0", capture.output[0])
        self.assertNotIn(text, capture.output[0])

    def test_repeated_slow_cuda_keeps_loaded_model_and_reports_latency(self):
        engine = self.engine()
        cuda_model = engine.asr_model
        engine._load_sensevoice_model = Mock()
        with (patch("app.managers.asr_engine.os.path.isfile", return_value=True),
              self.assertLogs("app.managers.asr_engine", level="INFO") as capture):
            for _ in range(8):
                self.assertEqual(self.transcribe(engine, 1.2), "自检完成")
            self.assertEqual(self.transcribe(engine, .05), "自检完成")
        self.assertEqual(sum("encoder_decode_ms=1200.0" in line for line in capture.output), 8)
        self.assertIs(engine.asr_model, cuda_model)
        self.assertEqual(engine.current_model, "sensevoice")
        engine._load_sensevoice_model.assert_not_called()
