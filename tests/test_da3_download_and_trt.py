from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np


class Da3DownloadAndTrtTests(unittest.TestCase):
    def test_chinese_ui_download_uses_hf_mirror_only(self) -> None:
        from offline import da3_depth

        with patch.dict(os.environ, {"PT_UI_LANGUAGE": "zh_CN"}, clear=True):
            urls = da3_depth.model_download_urls("base_hd")

        self.assertEqual(urls, [
            "https://hf-mirror.com/zerochocobo/DepthAnything3_ONNX/resolve/main/da3_base_1036.onnx"
        ])

    def test_hf_endpoint_override_is_respected(self) -> None:
        from offline import da3_depth

        with patch.dict(os.environ, {"HF_ENDPOINT": "https://example.test/"}, clear=True):
            urls = da3_depth.model_download_urls("base")

        self.assertEqual(urls, [
            "https://example.test/zerochocobo/DepthAnything3_ONNX/resolve/main/da3_base.onnx"
        ])

    def test_trt_cache_is_per_selected_preset(self) -> None:
        from offline import da3_depth

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            cache = root / "runtime_cache" / "da3_trt" / "base"
            cache.mkdir(parents=True)
            (cache / "base.engine").write_bytes(b"engine")

            with patch.object(da3_depth.config, "ROOT", root):
                self.assertTrue(da3_depth.trt_engine_cached("base"))
                self.assertFalse(da3_depth.trt_engine_cached("base_hd"))

    def test_build_trt_both_does_not_download_all_presets_first(self) -> None:
        from offline import two_dvr

        with (
            patch.object(two_dvr, "ensure_model_available", side_effect=AssertionError("should not be called")),
            patch.object(two_dvr, "_build_trt", return_value=0) as build_trt,
        ):
            rc = two_dvr.main(["build-trt", "--model", "both"])

        self.assertEqual(rc, 0)
        build_trt.assert_called_once_with("both")

    def test_zipdepth_can_fall_back_but_build_rejects_fallback_even_with_old_cache(self) -> None:
        from offline import da3_depth, player_depth, two_dvr

        for active in ("CPUExecutionProvider", "CUDAExecutionProvider"):
            session = MagicMock()
            session.get_providers.return_value = [active]
            with (
                self.subTest(active=active),
                tempfile.TemporaryDirectory() as raw,
                patch.object(da3_depth.config, "ROOT", Path(raw)),
                patch.dict(player_depth._SESSIONS, clear=True),
                patch.object(da3_depth.ort, "get_available_providers", return_value=[active]),
                patch.object(da3_depth.ort, "InferenceSession", return_value=session),
                patch.object(two_dvr, "log") as log,
            ):
                cache = Path(raw) / "runtime_cache" / "da3_trt" / "zipdepth"
                cache.mkdir(parents=True)
                (cache / "old.engine").write_bytes(b"engine")
                with self.assertLogs("offline.da3_depth", level="WARNING") as warnings:
                    engine = player_depth.session_for("trt", "zipdepth")
                self.assertEqual(engine.providers, [active])
                self.assertIn(active, warnings.output[0])
                self.assertEqual(two_dvr.main(["build-trt", "--model", "zipdepth"]), 1)
                self.assertIn(active, str(log.call_args_list))
                self.assertNotIn(" ready ", str(log.call_args_list))
                session.run.assert_called_once()

    def test_zipdepth_requires_nonempty_engine_for_exact_preset(self) -> None:
        from offline import da3_depth, two_dvr

        engine = SimpleNamespace(providers=[da3_depth.TRT_PROVIDER, "CUDAExecutionProvider"])
        with (
            tempfile.TemporaryDirectory() as raw,
            patch.object(da3_depth.config, "ROOT", Path(raw)),
            patch.object(two_dvr, "session_for", return_value=engine),
            patch.object(two_dvr, "log") as log,
        ):
            cache = Path(raw) / "runtime_cache" / "da3_trt" / "zipdepth_512"
            cache.mkdir(parents=True)
            (cache / "cache.timing").write_bytes(b"timing")
            (cache / "empty.engine").touch()
            (cache / "dir.engine").mkdir()
            other = cache.with_name("zipdepth")
            other.mkdir()
            (other / "other.engine").write_bytes(b"engine")
            cmd = ["build-trt", "--model", "zipdepth_512"]
            self.assertEqual(two_dvr.main(cmd), 1)
            self.assertNotIn(" ready ", str(log.call_args_list))
            (cache / "ok.engine").write_bytes(b"engine")
            self.assertEqual(two_dvr.main(cmd), 0)
            self.assertIn("zipdepth_512 ready on TensorrtExecutionProvider", str(log.call_args_list))

    def test_da3_build_checks_after_inference_and_no_installed_model_is_not_success(self) -> None:
        from offline import da3_depth, two_dvr

        session = MagicMock()
        session.get_providers.return_value = [da3_depth.TRT_PROVIDER]
        session.get_inputs.return_value = [SimpleNamespace(name="src", type="tensor(float)")]

        def fallback(*args):
            session.get_providers.return_value = ["CPUExecutionProvider"]
            return [np.ones((1, 518, 518), dtype=np.float32)]

        session.run.side_effect = fallback
        with (
            tempfile.TemporaryDirectory() as raw,
            patch.object(da3_depth.config, "ROOT", Path(raw)),
            patch.object(da3_depth.ort, "InferenceSession", return_value=session),
            patch.object(da3_depth.ort, "get_available_providers", return_value=[da3_depth.TRT_PROVIDER]),
            patch.object(two_dvr, "log") as log,
        ):
            self.assertEqual(two_dvr.main(["build-trt", "--model", "both"]), 1)
            session.run.assert_not_called()
            model = da3_depth.default_model_path("small")
            model.parent.mkdir(parents=True)
            model.touch()
            cache = Path(raw) / "runtime_cache" / "da3_trt" / "small"
            cache.mkdir(parents=True)
            (cache / "old.engine").write_bytes(b"engine")
            self.assertEqual(two_dvr.main(["build-trt", "--model", "small"]), 1)
            session.run.assert_called_once()
            self.assertIn("CPUExecutionProvider", str(log.call_args_list))
            self.assertNotIn(" ready ", str(log.call_args_list))

    def test_optional_nvds_warmup_checks_both_sessions(self) -> None:
        from offline import da3_depth, nvds_stabilizer, two_dvr

        engine = SimpleNamespace(providers=[da3_depth.TRT_PROVIDER])
        nvds = MagicMock(split=True)
        nvds.backbone_session.get_providers.return_value = ["CUDAExecutionProvider"]
        nvds.head_session.get_providers.return_value = ["CPUExecutionProvider"]
        with (
            patch.object(two_dvr, "session_for", return_value=engine),
            patch.object(da3_depth, "trt_engine_cached", return_value=True),
            patch.object(nvds_stabilizer, "warmup", return_value=nvds),
            patch.object(two_dvr, "log"),
        ):
            cmd = ["build-trt", "--model", "zipdepth", "--include-nvds"]
            self.assertEqual(two_dvr.main(cmd), 1)
            nvds.head_session.get_providers.return_value = ["CUDAExecutionProvider"]
            self.assertEqual(two_dvr.main(cmd), 0)

    def test_startup_warms_player_model_and_budgets_cache_load(self) -> None:
        import onnxruntime as ort
        import main
        from offline import da3_depth, player_depth

        for cached in (True, False):
            with (
                self.subTest(cached=cached),
                patch.object(main, "_passthrough_mode_enabled", return_value=True),
                patch.object(main.config, "TWO_DVR_MODEL", "zipdepth_512"),
                patch.object(ort, "get_available_providers", return_value=["TensorrtExecutionProvider"]),
                patch.object(da3_depth, "trt_engine_cached", side_effect=[cached, True]) as check,
                patch.object(player_depth, "model_path", return_value=MagicMock()),
                patch.object(player_depth, "session_for", return_value=SimpleNamespace(providers=[da3_depth.TRT_PROVIDER])) as warm,
                patch.object(main, "set_startup_phase") as phase,
                patch.object(main, "start_heartbeat"),
                patch.object(main, "stop_heartbeat"),
            ):
                main._warmup_da3_trt_if_needed(MagicMock(), step_total=3, provider_kind="trt")
            warm.assert_called_once_with("trt", "zipdepth_512")
            self.assertEqual(check.call_count, 2)
            self.assertTrue(all(c.args == ("zipdepth_512",) for c in check.call_args_list))
            for c in phase.call_args_list:
                self.assertGreaterEqual(c.kwargs["minimum_step_estimate_sec"], 30)
                self.assertEqual(c.kwargs["trt_building"], not cached)

    def test_startup_da3_warmup_failure_is_nonfatal(self) -> None:
        import main

        fake_log = SimpleNamespace(warning=MagicMock())

        with (
            patch.object(main, "_warmup_da3_trt_if_needed", side_effect=RuntimeError("boom")) as warmup,
            patch.object(main, "set_startup_phase") as set_phase,
        ):
            main._warmup_da3_trt_nonfatal(fake_log, step_total=4, provider_kind="trt")

        warmup.assert_called_once()
        fake_log.warning.assert_called_once()
        set_phase.assert_called_once()
        self.assertEqual(set_phase.call_args.args[0], "warmed")
        self.assertEqual(set_phase.call_args.kwargs["step"], "da3_trt_warning")


if __name__ == "__main__":
    unittest.main()
