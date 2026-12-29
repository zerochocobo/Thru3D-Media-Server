"""Run with PT_REALTIME_MATTE=lite512 to exercise installed weights."""
import os
import unittest
from pathlib import Path

import numpy as np


class RealtimeTier(unittest.TestCase):
    def test_selector_is_realtime_only(self):
        from ui.settings import Settings
        from unittest.mock import patch
        settings = Settings.__new__(Settings)
        settings.data = {"inference_backend": "tensorrt"}
        with patch.object(settings, "server_env", side_effect=lambda: {"PT_ONNX_PROVIDERS": "TensorrtExecutionProvider"}):
            self.assertEqual(settings.realtime_env()["PT_REALTIME_MATTE"], "lite512")
            for key in ("lite512", "t768"):
                settings.data["realtime_matte"] = key
                fast = settings.realtime_env()
                self.assertEqual(fast["PT_REALTIME_MATTE"], "lite512")
                self.assertIn("TensorrtExecutionProvider", fast["PT_ONNX_PROVIDERS"])
            settings.data["realtime_matte"] = "rvm"
            self.assertEqual(settings.realtime_env()["PT_ONNX_PROVIDERS"], "TensorrtExecutionProvider")
            self.assertNotIn("PT_REALTIME_MATTE", settings.server_env())
            self.assertEqual(settings.data["inference_backend"], "tensorrt")

    def test_custom_trt_keeps_selected_graph(self):
        import config
        import main
        from unittest.mock import Mock, patch

        with patch.dict(os.environ, {}, clear=True), patch.dict(vars(config)):
            for tier in ("lite512", "t768"):
                os.environ["PT_REALTIME_MATTE"] = tier
                config.ONNX_PROVIDERS = ["TensorrtExecutionProvider"]
                config.configure_realtime_matte()
                graph = config.MODEL_PATH
                self.assertEqual(config.MATTING_INPUT_SIZE, 512)
                with patch.object(main, "load_manifest", side_effect=AssertionError):
                    self.assertTrue(main._validate_tensorrt_provider(Mock()))
                self.assertEqual(config.MODEL_PATH, graph)
                self.assertEqual(config.ONNX_PROVIDERS, main.TRT_PROVIDER_CHAIN.split(","))

    def test_server_default_and_overrides(self):
        import config
        from unittest.mock import patch
        with patch.dict(os.environ, {}, clear=True), patch.dict(vars(config)):
            original = config.MODEL_PATH
            os.environ["PT_REALTIME_MATTE"] = "rvm"
            config.configure_realtime_matte()
            self.assertEqual(config.MODEL_PATH, original)
            del os.environ["PT_REALTIME_MATTE"]
            os.environ["PT_MODEL_PATH"] = "custom.onnx"
            config.configure_realtime_matte()
            self.assertEqual(config.MODEL_PATH, original)
            del os.environ["PT_MODEL_PATH"]
            config.configure_realtime_matte()
            self.assertEqual(config.MODEL_PATH.name, "thru3d_video512.onnx")
            self.assertEqual(config.MATTING_INPUT_SIZE, 512)

    @unittest.skipUnless(os.getenv("PT_REALTIME_MATTE") == "lite512", "requires weights")
    def test_stream(self):
        import config
        config.configure_realtime_matte()
        from utils.runtime_dll_paths import apply_runtime_dll_paths
        apply_runtime_dll_paths()
        import onnxruntime as ort
        if hasattr(ort, "preload_dlls") and "CUDAExecutionProvider" in config.ONNX_PROVIDERS:
            ort.preload_dlls()
        from pipeline.matting import Matter
        size, name = (512, "thru3d_video512.onnx")
        self.assertEqual(Path(config.MODEL_PATH).name, name)
        self.assertEqual(config.MATTING_INPUT_SIZE, size)
        self.assertTrue(config.MATTING_SQUARE)
        self.assertEqual(config.RVM_DOWNSAMPLE_RATIO, 1.)
        requested_trt = "TensorrtExecutionProvider" in config.ONNX_PROVIDERS
        net = Matter(warmup_runs=1)
        self.assertEqual(net._matting_size_for(1920, 1080), (size, size))
        self.assertEqual(net._matting_size_for(320, 240), (size, size))
        self.assertEqual(len(net.input_names), 5)
        print(net.sess.get_providers(), "IOBinding", net._rvm_iobinding_enabled)
        if requested_trt:
            self.assertTrue(net._rvm_trt_active)
            self.assertTrue(net._rvm_iobinding_enabled)
        self.assertTrue(net._model_supports_batch2)
        rng = np.random.default_rng(512)
        frame = rng.integers(0,256,(size,2*size,3),np.uint8)
        def predict(image):
            net.reset_state()
            results = []
            for _ in range(3):
                a = net.alpha(image).copy()
                self.assertEqual(a.shape,image.shape[:2])
                self.assertTrue(np.isfinite(a).all())
                results.append(a)
            return np.stack(results)
        pair = predict(frame)
        left = predict(frame[:,:size].copy())
        right = predict(frame[:,size:].copy())
        np.testing.assert_allclose(pair, np.concatenate([left,right],axis=2), atol=.002)
        np.testing.assert_allclose(pair, predict(frame), atol=.002)
        net.reset_state()
        self.assertEqual(net.composite_green(frame).shape, frame.shape)
        if net._rvm_iobinding_enabled:
            import cupy as cp
            x = frame.reshape(size,2,size,3).transpose(1,3,0,2)[:,::-1]
            x = np.ascontiguousarray(x, dtype=np.float32) / 255
            net.reset_state()
            for _ in range(4):
                expected = net._run_rvm(x)
                actual = cp.asnumpy(net._run_rvm_iobinding_from_dev(cp.asarray(x)))
                np.testing.assert_allclose(actual, expected, atol=.002)
            self.assertFalse(net._rvm_iobinding_failed)


if __name__ == "__main__":
    unittest.main()
