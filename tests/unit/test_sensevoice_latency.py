import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from app.managers.asr_engine import ASREngine, _SLOW_ENCODER_STREAK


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
        engine._int8_fallback_unavailable = False
        engine._gpu_available = {"onnx_provider": "CUDAExecutionProvider"}
        engine.asr_frontend = Mock()
        engine.asr_frontend.get_features.return_value = np.zeros((24, 560), dtype=np.float32)
        engine.asr_model = Mock(return_value="自检完成")
        return engine

    def transcribe(self, engine, encoder_seconds, seconds=1):
        waveform = np.zeros(16000 * seconds, dtype=np.float32)
        with patch("app.managers.asr_engine.time.perf_counter", side_effect=[0., .002, .002 + encoder_seconds]):
            return engine.transcribe(None, waveform)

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
