import os
import site
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.fixture(scope="module")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    handles = []
    if hasattr(os, "add_dll_directory"):
        for root in site.getsitepackages():
            for name in ("PySide6", "shiboken6"):
                path = Path(root) / name
                if path.is_dir():
                    handles.append(os.add_dll_directory(str(path)))
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])
    for handle in handles:
        handle.close()


@pytest.mark.parametrize("key", ["thru3d", "thru3d_512", "zipdepth", "zipdepth_512", "zipdepth_1024"])
def test_config_builds_current_graph_and_keeps_other_model_caches(tmp_path, key, qt_app):
    from ui.widgets import trt_cache_dialog as dialog
    from utils.player_models import graph_path
    other = tmp_path / "runtime_cache/trt_engines/keep.engine"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"keep")
    graph = graph_path(tmp_path, key)
    graph.parent.mkdir(parents=True)
    graph.write_bytes(b"test")
    libs = SimpleNamespace(frozen=True, ready=True, gpu_name="GPU", compute_capability="", lib_dir=tmp_path)
    with (
        patch.object(dialog, "ROOT", tmp_path),
        patch.object(dialog, "check_tensorrt_runtime_libs", return_value=libs),
        patch.object(dialog, "two_dvr_command", return_value=("pt_core.exe", ["two_dvr"])),
        patch.object(dialog, "HiddenProcess") as process,
        patch.object(dialog, "base_environment", return_value={}),
    ):
        window = dialog.TensorRTConfigDialog(SimpleNamespace(t=lambda key: key), model_key=key)
        assert "FP16" in window.info.text()
        assert window._status() == "missing"
        window.build_button.click()
        process.return_value.start.assert_called_once_with(
            "pt_core.exe", ["two_dvr", "build-trt", "--model", key], env={})
        engine = tmp_path / "runtime_cache/da3_trt" / key / "preset.engine"
        engine.parent.mkdir(parents=True, exist_ok=True)
        engine.write_bytes(b"x" * (1024 * 1024))
        window._build_finished(0)
        assert window._status() == "ready"
        window.delete_button.click()
        assert not engine.exists()
        assert other.read_bytes() == b"keep"
        window.close()
        qt_app.processEvents()


def test_depth_cuda_search_is_forwarded(monkeypatch):
    from offline import da3_depth
    monkeypatch.setattr(da3_depth.ort, "get_available_providers", lambda: ["CUDAExecutionProvider"])
    monkeypatch.setattr(da3_depth.config, "CUDA_CUDNN_CONV_ALGO_SEARCH", "HEURISTIC")
    assert da3_depth.onnx_providers("cuda", "zipdepth")[0] == (
        "CUDAExecutionProvider", {"cudnn_conv_algo_search": "HEURISTIC"})
