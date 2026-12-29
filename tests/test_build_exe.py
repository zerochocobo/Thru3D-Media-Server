from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build_exe
import make_update_package
from utils.player_models import VIDEO_MODELS, graph_path, manifest_path


class BuildExeTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = build_exe.ROOT / "build"
        scratch.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.site = self.root / "site-packages"
        self.package = self.root / "build" / "package"
        self.dist = self.package / "dist" / build_exe.APP_NAME
        (self.site / "tensorrt_libs").mkdir(parents=True, exist_ok=True)
        for name in (
            "nvinfer_10.dll",
            "nvinfer_plugin_10.dll",
            "nvonnxparser_10.dll",
            "nvinfer_builder_resource_sm75_10.dll",
        ):
            (self.site / "tensorrt_libs" / name).write_bytes(b"dll")
        patchers = [
            patch.object(build_exe, "ROOT", self.root),
            patch.object(build_exe, "BUILD_DIR", self.package),
            patch.object(build_exe, "SITE_PACKAGES", self.site),
            patch.object(build_exe, "DIST_DIR", self.dist),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_package_isolated_from_existing_dist_specs_and_build_outputs(self) -> None:
        build_exe.configure_build_dir(Path("build/stable"))
        output = self.root / "build/stable"
        self.assertEqual(build_exe.DIST_DIR, output / "dist" / build_exe.APP_NAME)
        keep = [
            self.root / "build/report.txt",
            self.root / "dist" / build_exe.APP_NAME / "user.ini",
            self.root / "pt_core.spec",
            self.root / "Thru3D_Media_Server.spec",
            output / "work/other/job.txt",
        ]
        clean = [
            output / "dist" / build_exe.APP_NAME / "old.exe",
            output / "spec/pt_core.spec",
            output / "work/pt_core/old.toc",
        ]
        for path in keep + clean:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"data")
        build_exe.clean()
        self.assertTrue(all(path.is_file() for path in keep))
        self.assertFalse(any(path.exists() for path in clean))
        for path in ("build", "dist", "build/../src", self.root.parent):
            with self.subTest(path=path), self.assertRaises(build_exe.BuildError):
                build_exe.configure_build_dir(Path(path))

    def test_default_update_source_matches_full_package(self) -> None:
        self.assertEqual(make_update_package.DEFAULT_SOURCE, build_exe.DEFAULT_BUILD_DIR / "dist" / build_exe.APP_NAME)
        self.assertEqual(make_update_package.DEFAULT_OUTPUT.parent, make_update_package.DEFAULT_SOURCE.parent)

    def test_unset_cuda_variables_do_not_scan_working_tree(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(build_exe.search_roots_for_runtime_dlls(), [self.site])

    def test_offline_package_uses_both_local_tools_and_only_model_instructions(self) -> None:
        base = self.root / ".base" / build_exe.APP_NAME
        base.mkdir(parents=True)
        (base / "ffprobe.exe").write_bytes(b"probe")

        def version(cmd, **kwargs):
            tool = Path(cmd[0])
            self.assertEqual(tool.parent, self.dist)
            self.assertEqual(cmd[1:], ["-version"])
            return subprocess.CompletedProcess(cmd, 0, f"{tool.stem} version test".encode())

        with patch.dict(os.environ, {"PT_FFMPEG_BIN": ""}), patch.object(subprocess, "run", side_effect=version):
            with self.assertRaisesRegex(build_exe.BuildError, "ffmpeg.exe"):
                build_exe.copy_offline_runtime()
            (base / "ffmpeg.exe").write_bytes(b"encoder")
            for name in (
                "get_rvm_model_readme.txt", "get_matanyone2_model_readme.txt",
                "sam3_onnx/download_sam3-onnx-models.txt", "yolo26m/get_yolo26m_model_readme.txt",
                "efficientsam/get_efficientsam_model_readme.txt", "sam3_onnx/sam3_decoder.onnx",
            ):
                path = self.root / "models" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"data")
            build_exe.copy_offline_runtime()
            self.assertEqual((self.dist / "ffmpeg.exe").read_bytes(), b"encoder")
            self.assertEqual((self.dist / "ffprobe.exe").read_bytes(), b"probe")
            self.assertTrue((self.dist / "models/get_matanyone2_model_readme.txt").exists())
            self.assertFalse(list(self.dist.rglob("*.onnx")))

    def test_frozen_providers_require_matching_cuda12_wheel(self) -> None:
        capi = self.dist / "_internal" / "onnxruntime" / "capi"
        capi.mkdir(parents=True)
        expected = {name: hashlib.sha256(name.encode()).hexdigest() for name in build_exe.ORT_PROVIDER_HASHES}
        with patch.object(build_exe, "ORT_PROVIDER_HASHES", expected):
            for name in expected:
                (capi / name).write_bytes(name.encode())
            build_exe.verify_ort_providers()
            for name in expected:
                (capi / name).write_bytes(b"other wheel")
                with self.assertRaisesRegex(build_exe.BuildError, name):
                    build_exe.verify_ort_providers()
                (capi / name).write_bytes(name.encode())

    def test_ort_cuda_missing_or_empty_cufft_fails_validation(self) -> None:
        internal = self.dist / "_internal"
        internal.mkdir(parents=True)
        for name in ("cudnn64_9.dll", "cublas64_12.dll", "cublasLt64_12.dll", "cudart64_12.dll", "nvrtc64_120_0.dll"):
            (internal / name).write_bytes(b"dll")
        cufft = internal / "cufft64_11.dll"
        with self.assertRaisesRegex(build_exe.BuildError, "cufft64_11"):
            build_exe.verify_ort_cuda_ep_runtime()
        cufft.touch()
        with self.assertRaisesRegex(build_exe.BuildError, "cufft64_11"):
            build_exe.verify_ort_cuda_ep_runtime()
        cufft.write_bytes(b"dll")
        build_exe.verify_ort_cuda_ep_runtime()

    def test_frozen_probe_requires_packaged_cudart_even_on_zero_exit(self) -> None:
        dll = self.dist / "_internal" / "cudart64_12.dll"
        dll.parent.mkdir(parents=True)
        dll.write_bytes(b"dll")
        success = json.dumps({"status": "ok", "abs_path": str(dll)}).encode()
        for code, response in (
            (1, success),
            (0, b""),
            (0, b"not JSON"),
            (0, b'{"status": "not-found", "abs_path": null}'),
            (0, b'{"status": "ok", "abs_path": null}'),
            (0, b'{"status": "ok", "abs_path": "cudart64_12.dll"}'),
            (0, json.dumps({"status": "ok", "abs_path": str(self.root / dll.name)}).encode()),
        ):
            with (
                self.subTest(code=code, response=response),
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, response)),
                self.assertRaises(build_exe.BuildError),
            ):
                build_exe.run_frozen_probe({})
        stdout = b"diagnostic\r\n" + success + b"\r\n\r\n"
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout)) as run:
            build_exe.run_frozen_probe({})
        self.assertEqual(run.call_args.args[0][1:], [
            "-m", "cuda.pathfinder._dynamic_libs.dynamic_lib_subprocess", "canary", "cudart",
        ])
        self.assertEqual(run.call_args.kwargs["cwd"], self.dist)

    def test_packaged_player_assets_and_exact_model_hashes(self) -> None:
        internal = self.dist / "_internal"
        shader_dir = internal / "offline/player_shaders"
        shader_dir.mkdir(parents=True)
        (internal / "player_depth.dll").write_bytes(b"native")
        (internal / "offline/player_native").mkdir()
        (internal / "offline/player_native/LICENSE").write_bytes(b"license")
        for name in ("stretch.cu", "window.frag", "lift.frag", "down.frag", "across.frag", "reach.frag", "frame.frag"):
            (shader_dir / name).write_bytes(b"shader")
        models = self.dist / "models/ZipDepth"
        models.mkdir(parents=True)
        (models / "LICENSE.txt").write_bytes(b"license")
        for key, (width, height, name) in VIDEO_MODELS.items():
            graph = graph_path(self.dist, key)
            graph.write_bytes(name.encode())
            metadata = {"width": width, "height": height,
                        "frozen_onnx_sha256": hashlib.sha256(graph.read_bytes()).hexdigest()}
            manifest_path(self.dist, key).write_text(json.dumps(metadata), encoding="utf-8")
        build_exe.verify_player_depth_runtime()
        (models / "video_512.onnx").write_bytes(b"replaced")
        with self.assertRaisesRegex(build_exe.BuildError, "checksum mismatch"):
            build_exe.verify_player_depth_runtime()
        (shader_dir / "reach.frag").unlink()
        with self.assertRaisesRegex(build_exe.BuildError, "reach.frag"):
            build_exe.verify_player_depth_runtime()
        (internal / "player_depth.dll").unlink()
        with self.assertRaisesRegex(build_exe.BuildError, "player_depth.dll"):
            build_exe.verify_player_depth_runtime()

    def test_copy_ort_tensorrt_ep_dependencies(self) -> None:
        build_exe.copy_ort_tensorrt_ep_dependencies()
        copied = self.dist / "_internal" / "tensorrt_libs"
        self.assertFalse((copied / "nvinfer_10.dll").exists())
        self.assertTrue((copied / "nvinfer_plugin_10.dll").exists())
        self.assertTrue((copied / "nvonnxparser_10.dll").exists())
        self.assertFalse((copied / "nvinfer_builder_resource_sm75_10.dll").exists())

    def test_verify_ort_tensorrt_ep_runtime(self) -> None:
        capi = self.dist / "_internal" / "onnxruntime" / "capi"
        trt = self.dist / "_internal" / "tensorrt_libs"
        capi.mkdir(parents=True, exist_ok=True)
        trt.mkdir(parents=True, exist_ok=True)
        (capi / "onnxruntime_providers_tensorrt.dll").write_bytes(b"dll")
        for name in ("nvinfer_plugin_10.dll", "nvonnxparser_10.dll"):
            (trt / name).write_bytes(b"dll")
        build_exe.verify_ort_tensorrt_ep_runtime()

    def test_verify_ort_tensorrt_ep_runtime_fails_when_provider_missing(self) -> None:
        with self.assertRaises(build_exe.BuildError):
            build_exe.verify_ort_tensorrt_ep_runtime()

    def test_build_server_embeds_internal_python_modules_without_source_data(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *, env: dict[str, str]) -> None:
            calls.append(cmd)

        with (
            patch.object(build_exe, "run", side_effect=fake_run),
            patch("tools.build_player_depth.build", return_value=Path("player_depth.dll")) as native,
        ):
            build_exe.build_server(["pyinstaller"], {})

        native.assert_called_once_with(build_root=self.package / "work")
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        add_data = [cmd[index + 1] for index, token in enumerate(cmd) if token == "--add-data"]
        hidden_imports = [cmd[index + 1] for index, token in enumerate(cmd) if token == "--hidden-import"]
        collected_submodules = [cmd[index + 1] for index, token in enumerate(cmd) if token == "--collect-submodules"]
        self.assertIn(f"{self.root / 'resources'};resources", add_data)
        self.assertIn(f"{self.root / 'offline/player_shaders'};offline/player_shaders", add_data)
        for name in ("dist", "work", "spec"):
            self.assertEqual(cmd[cmd.index(f"--{name}path") + 1], str(self.package / name))
        self.assertIn("player_depth.dll;.", cmd)
        self.assertIn("glcontext", cmd)
        self.assertNotIn("tools;tools", add_data)
        self.assertNotIn("offline;offline", add_data)
        self.assertIn("offline.convert", hidden_imports)
        self.assertIn("offline.two_dvr", hidden_imports)
        self.assertIn("tools.offline_passthrough", hidden_imports)
        self.assertIn("tools.offline_alpha_passthrough", hidden_imports)
        self.assertIn("tools.warmup_offline_trt", hidden_imports)
        self.assertIn("tools.generate_yoloworld_person_txt_feats", hidden_imports)
        self.assertIn("offline", collected_submodules)


if __name__ == "__main__":
    unittest.main()
