"""Video depth inference (utils/player_models.py) and VRPassthroughPlayer's shot-local depth state."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

import config
from utils.player_models import LIVE_DEFAULT, VIDEO_MODELS, graph_path

MODEL = LIVE_DEFAULT
WIDTH, HEIGHT, _ = VIDEO_MODELS[MODEL]
_SESSIONS = {}
_SESSION_LOCK = threading.Lock()


def trace_stage(stage, started):
    """Optional stage timings for frozen and source conversion jobs."""
    now = time.perf_counter()
    if os.getenv("PT_2DVR_TIMING") == "1":
        print(f"[2dvr-timing] {stage} {now - started:.3f}s", flush=True)
    return now


class VideoModel:
    def __init__(self, session, variant=MODEL, size=(WIDTH, HEIGHT)):
        self.session = session
        self.variant = variant
        self.size = size
        self.input = session.get_inputs()[0]
        self.output = session.get_outputs()[0].name

    @property
    def providers(self):
        return self.session.get_providers()

    def inverse_depth(self, rgb):
        tensor = rgb
        if self.variant not in VIDEO_MODELS:
            from offline.da3_depth import IMAGENET_MEAN, IMAGENET_STD
            if self.input.type == "tensor(uint8)":
                tensor = np.rint(rgb.transpose(1, 2, 0) * 255).astype(np.uint8)
            else:
                tensor = (rgb - IMAGENET_MEAN) / IMAGENET_STD
        result = self.session.run([self.output], {self.input.name: np.ascontiguousarray(tensor[None])})[0]
        if self.variant not in VIDEO_MODELS:
            result = np.reciprocal(np.maximum(result, 1e-6))
        return result.reshape(self.size[1], self.size[0])


def model_path(variant):
    return graph_path(config.ROOT, variant)


def session_for(provider="trt", variant=LIVE_DEFAULT):
    import onnxruntime as ort
    from offline.da3_depth import onnx_providers, warn_depth_fallback

    key = provider, variant
    width, height, _ = VIDEO_MODELS[variant]
    with _SESSION_LOCK:
        if key not in _SESSIONS:
            providers = onnx_providers(provider, variant)
            options = ort.SessionOptions()
            options.intra_op_num_threads = 4
            started = time.perf_counter()
            session = ort.InferenceSession(str(model_path(variant)), sess_options=options, providers=providers)
            started = trace_stage("session", started)
            session.run(["depth"], {"src": np.zeros((1, 3, height, width), np.float32)})
            trace_stage("first-inference", started)
            warn_depth_fallback(variant, provider, session.get_providers())
            _SESSIONS[key] = VideoModel(session, variant, (width, height))
        return _SESSIONS[key]


@lru_cache(maxsize=1)
def _library():
    if getattr(sys, "frozen", False):
        path = Path(sys._MEIPASS) / "player_depth.dll"
    else:
        from tools.build_player_depth import build
        path = build()
    dll = ctypes.CDLL(str(path))
    handle, integer = ctypes.c_void_p, ctypes.c_int
    array = np.ctypeslib.ndpointer(dtype=np.float32, flags="C_CONTIGUOUS")
    dll.depth_new.argtypes = [integer, integer]
    dll.depth_new.restype = handle
    dll.depth_free.argtypes = [handle]
    dll.depth_free.restype = None
    dll.depth_input.argtypes = [handle, array]
    dll.depth_analyze.argtypes = [handle, array, integer, integer, integer, integer]
    dll.depth_process.argtypes = [handle, array, integer, integer, integer, integer, integer,
                                  ctypes.c_float, ctypes.c_bool, array]
    return dll


def content_size(width, height, model_size):
    scale = min(model_size[0] / width, model_size[1] / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _luma(rgb):
    return cv2.transform(rgb, np.array([[0.2126, 0.7152, 0.0722]], np.float32))


def _steady_edges(near, rgb):
    # steady_pack_body / steady_box_fragment: 7x7 guided filter, truncated at frame edges.
    guide = _luma(rgb) / 255.0
    area = cv2.boxFilter(np.ones_like(near), -1, (7, 7), normalize=False, borderType=cv2.BORDER_CONSTANT)

    def mean(a):
        return cv2.boxFilter(a, -1, (7, 7), normalize=False, borderType=cv2.BORDER_CONSTANT) / area

    g, p = mean(guide), mean(near)
    slope = (mean(guide * near) - g * p) / (np.maximum(mean(guide * guide) - g * g, 0) + 2.5e-4)
    return np.clip(mean(slope) * guide + mean(p - slope * g), 0, 1)


class PlayerDepth:
    """One instance per clip/seek stream. Only the stateless ORT session is shared."""

    def __init__(self, session, shift, stretch):
        self.session = session
        self.shift = shift
        self.stretch = stretch
        # Each depth state processes a single ordered stream. Keep its input
        # arrays local to the stream, never on the shared inference session.
        w, h = session.size
        self._canvas = np.empty((h, w, 3), np.uint8)
        self._rgb = np.empty((3, h, w), np.float32)
        self._source = np.empty_like(self._rgb)
        self._near = np.empty((h, w), np.float32)
        self.dll = _library()
        self.handle = self.dll.depth_new(*session.size)
        if not self.handle:
            raise MemoryError("Cannot allocate video depth state")
        self._release = weakref.finalize(self, self.dll.depth_free, self.handle)
        self._analysis = ThreadPoolExecutor(1, thread_name_prefix="depth-motion") if w >= 512 else None

    def close(self):
        if self._analysis is not None:
            self._analysis.shutdown()
        self._release()

    def prepare(self, small_rgb, frame_step=1, *, device_filter=None):
        if not self._release.alive:
            raise RuntimeError("Video depth state is closed")
        width, height = self.session.size
        h, w = small_rgb.shape[:2]
        if small_rgb.shape != (h, w, 3) or small_rgb.dtype != np.uint8 or not (0 < w <= width and 0 < h <= height):
            raise ValueError("Video depth input must be a model-sized RGB8 picture")
        x, y = (width - w) // 2, (height - h) // 2
        canvas = cv2.copyMakeBorder(small_rgb, y, height - h - y, x, width - w - x,
                                    cv2.BORDER_REPLICATE, dst=self._canvas)
        rgb, source = self._rgb, self._source
        np.copyto(rgb, canvas.transpose(2, 0, 1))
        rgb /= 255.
        np.copyto(source, rgb)
        if self.dll.depth_input(self.handle, source) < 0:
            raise RuntimeError("Video depth input preparation failed")
        args = (self.handle, rgb, x, y, w, h)
        if self._analysis is None:
            inv = self.session.inverse_depth(source)
            status = self.dll.depth_analyze(*args)
        else:
            # Only the model reads source. Analysis reads the unmodified RGB,
            # and must stop using the per-stream buffers even on inference failure.
            analysis = self._analysis.submit(self.dll.depth_analyze, *args)
            try:
                inv = self.session.inverse_depth(source)
            finally:
                status = analysis.result()
        if status < 0:
            raise RuntimeError("Video depth analysis failed")
        near = self._near
        if self.dll.depth_process(self.handle, inv, max(1, frame_step), x, y, w, h,
                                  self.shift, self.stretch, near) < 0:
            raise RuntimeError("Video depth stabilization failed")
        near *= 255.
        np.rint(near, out=near)
        if not self.stretch:
            return np.ascontiguousarray(near[y:y+h, x:x+w], dtype=np.uint8)
        if device_filter is not None:
            filtered = device_filter(near.astype(np.uint8), _luma(canvas))
            cropped = filtered[y:y+h, x:x+w]
            return cropped if cropped.flags.c_contiguous else cropped.copy()
        near /= 255.
        near = _steady_edges(near, canvas)
        return np.ascontiguousarray(np.rint(near[y:y+h, x:x+w] * 255), dtype=np.uint8)
