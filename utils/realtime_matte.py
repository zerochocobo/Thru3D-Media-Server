"""Shared deployment weights and the subset available to the realtime server."""

DEFAULT_MATTE = "lite512"
REALTIME_CHOICES = ("rvm", DEFAULT_MATTE)
SELF_TRAINED = {
    "lite512": ("thru3d_video512.onnx", 512),
    "t768": ("thru3d_t768.onnx", 768),
}


def self_trained_size(filename: str) -> int | None:
    return next((size for name, size in SELF_TRAINED.values() if name == filename), None)


def prepare_offline_runtime(model: str | None) -> None:
    """Load the T768 CUDA dependencies before the video codec loads its DLLs."""
    from pathlib import Path

    if not model or Path(model).name != SELF_TRAINED["t768"][0]:
        return
    from utils.runtime_dll_paths import apply_runtime_dll_paths

    apply_runtime_dll_paths()
    import onnxruntime as ort

    if hasattr(ort, "preload_dlls"):
        ort.preload_dlls()


def selected_matte(value) -> str:
    key = str(value).strip().lower()
    return key if key in REALTIME_CHOICES else DEFAULT_MATTE
