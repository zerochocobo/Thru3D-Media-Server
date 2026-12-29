"""Video depth graphs shared by the server, converter and desktop UI: the project's own Thru3D depth model, which is the
default, and the player's frozen ZipDepth graphs. A map of one size takes the same time from either; the smaller size is
what makes a film faster (1080p on an RTX 5060 Ti: about 103 frames a second at 384x224, 79 at 512x288)."""
from pathlib import Path

VIDEO_MODELS = {
    "thru3d": (384, 224, "thru3d_depth384.onnx"),
    "thru3d_512": (512, 288, "thru3d_depth512.onnx"),
    "zipdepth": (384, 224, "video.onnx"),
    "zipdepth_512": (512, 288, "video_512.onnx"),
    "zipdepth_1024": (1024, 576, "video_1024.onnx"),
}
LIVE_MODELS = ("thru3d", "thru3d_512", "zipdepth", "zipdepth_512")
LIVE_DEFAULT = "thru3d"
OFFLINE_DEFAULT = "thru3d_512"


def live_model(value):
    return value if value in LIVE_MODELS else LIVE_DEFAULT


def graph_path(root, key):
    """The Thru3D graphs lie beside the project's matting graphs, ZipDepth in its own folder."""
    models = Path(root) / "models"
    return (models if key.startswith("thru3d") else models / "ZipDepth") / VIDEO_MODELS[key][2]


def manifest_path(root, key):
    graph = graph_path(root, key)
    return graph.with_name(graph.name.replace("video", "manifest")).with_suffix(".json")


def label(key):
    width, height, _ = VIDEO_MODELS[key]
    return f"{'Thru3D' if key.startswith('thru3d') else 'ZipDepth'} ({width}×{height})"
