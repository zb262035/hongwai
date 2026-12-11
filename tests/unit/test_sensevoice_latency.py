import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from app import vad_fsmn
from app.config import FSMN_VAD_MODEL_DIR
from app.managers.asr_engine import ASREngine, _SLOW_ENCODER_STREAK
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
        engine._slow_cuda_runs = 0
        engine._sensevoice_loaded_at = None
        engine._sensevoice_last_completed_at = None
        engine._int8_fallback_unavailable = False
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

    def test_slow_frontend_reports_phases_without_counting_as_slow_cuda(self):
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
        self.assertEqual(engine._slow_cuda_runs, 0)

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

    def test_only_consecutive_slow_short_cuda_segments_trigger_switch(self):
        engine = self.engine()
        engine._load_sensevoice_model = Mock()
        with patch("app.managers.asr_engine.os.path.isfile", return_value=True):
            for _ in range(_SLOW_ENCODER_STREAK - 1):
                self.assertEqual(self.transcribe(engine, .8), "自检完成")
            self.transcribe(engine, .8, seconds=12)
            self.assertEqual(engine._slow_cuda_runs, _SLOW_ENCODER_STREAK - 1)
            self.transcribe(engine, .06)
            self.assertEqual(engine._slow_cuda_runs, 0)
            for _ in range(_SLOW_ENCODER_STREAK):
                self.transcribe(engine, .8)
            engine._load_sensevoice_model.assert_not_called()

            def use_cpu():
                self.assertEqual(engine.current_model, "sensevoice-int8")
                engine._model_loaded["sensevoice-int8"] = True
                engine.asr_model = Mock(return_value="进行训练")

            engine._load_sensevoice_model.side_effect = use_cpu
            self.assertEqual(self.transcribe(engine, .05), "进行训练")
            self.assertEqual(engine._model_loaded, {"sensevoice-int8": True})
            engine._load_sensevoice_model.assert_called_once()

    def test_load_failure_retains_working_session_and_limits_retries(self):
        engine = self.engine()
        engine._slow_cuda_runs = _SLOW_ENCODER_STREAK
        cuda_model = engine.asr_model
        engine._load_sensevoice_model = Mock()
        with patch("app.managers.asr_engine.os.path.isfile", return_value=True):
            for _ in range(_SLOW_ENCODER_STREAK + 2):
                self.assertEqual(self.transcribe(engine, .8), "自检完成")
        self.assertIs(engine.asr_model, cuda_model)
        self.assertEqual(engine.current_model, "sensevoice")
        engine._load_sensevoice_model.assert_called_once()
