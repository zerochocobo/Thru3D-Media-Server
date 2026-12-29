"""Processing settings and GPU stages for seekable video effects.

Imports stay light until a stage is constructed. A layout owns a settings
snapshot so its frame cache never mixes different live control values.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import config


def effect_settings(mode: str, path: Path) -> dict:
    from utils.runtime_settings import get_face_beauty, get_light_match
    from pipeline.subtitles import find_subtitle_for_video

    prefixes = {
        "green": ("RVM_", "COMPOSITE_"),
        "alpha": ("RVM_", "ALPHA_"),
        "superres": ("RTX_VSR_",),
        "dlss5": ("DLSS5_",),
        "face_beauty": ("FACE_BEAUTY_",),
        "two_dvr": ("TWO_DVR_",),
        "rm": ("RM_",),
    }.get(mode, ()) + ("SUBTITLE_", "PASSTHROUGH_PYNV_", "PASSTHROUGH_HEVC_")
    values = {k: v for k, v in vars(config).items()
              if k.startswith(prefixes) and (v is None or isinstance(v, (str, int, float, bool, tuple)))}
    values["COMPOSITE_BG_RGB"] = config.COMPOSITE_BG_RGB
    snapshot = {"config": values}
    if mode == "two_dvr":
        snapshot["stereo_pipeline"] = 2  # Sequential capped seeks and GPU steady edges.
    if mode in {"green", "alpha"}:
        # Keep the version in the snapshot for the GPU table cache; the digest
        # below ignores it so returning to identical settings reuses frames.
        snapshot["light_match"] = get_light_match().to_dict()
    if mode == "face_beauty":
        snapshot["face_beauty"] = get_face_beauty().to_dict()
    subtitle = find_subtitle_for_video(path)
    if subtitle is not None:
        st = subtitle.stat()
        snapshot["subtitle_projection"] = 2
        snapshot["subtitle"] = (str(subtitle), st.st_size, st.st_mtime_ns)
    return snapshot


def stage_config(settings: dict | None):
    return SimpleNamespace(**(vars(config) | (settings or {}).get("config", {})))


def settings_digest(settings: dict | None) -> str:
    clean = {k: ({n: v for n, v in value.items() if n != "version"}
                 if isinstance(value, dict) else value)
             for k, value in (settings or {}).items()}
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()


def iter_stage_frames(stage, frames):
    """Preserve presentation indices for both single-frame and chunk stages."""
    if hasattr(stage, "iter_process"):
        yield from stage.iter_process(frames)
    else:
        for index, frame in frames:
            yield index, stage.process(frame, index)


class _RgbStage:
    def __init__(self, width: int, height: int, *, output_width: int | None = None, output_height: int | None = None, settings=None):
        import cupy as cp
        from offline.two_dvr_pynv import _NV12_RGB_KERNELS

        self.cp = cp
        self.config = stage_config(settings)
        self.width, self.height = width, height
        self.out_w, self.out_h = output_width or width, output_height or height
        module = cp.RawModule(code=_NV12_RGB_KERNELS)
        self.module = module
        self.to_rgb = module.get_function("nv12_to_rgb")
        self.p016_to_rgb = module.get_function("p016_to_rgb")
        self.to_nv12 = module.get_function("rgb_to_nv12")
        self.block = (16, 16, 1)
        self.grid = ((width + 15) // 16, (height + 15) // 16, 1)
        self.out_grid = ((self.out_w + 15) // 16, (self.out_h + 15) // 16, 1)
        self.ring = [cp.empty((self.out_h * 3 // 2, self.out_w), cp.uint8)
                     for _ in range(max(2, int(config.PASSTHROUGH_NV12_RING_SLOTS)))]

    @property
    def output_size(self):
        return self.out_w, self.out_h

    def rgb(self, frame):
        import numpy as np
        from pipeline.pynv_io import GpuP016Frame

        cp = self.cp
        rgb = cp.empty((self.height, self.width, 3), cp.uint8)
        p016 = isinstance(frame, GpuP016Frame)
        dtype = cp.uint16 if p016 else cp.uint8
        y = frame.y.as_cupy(dtype).reshape(self.height, self.width)
        uv = frame.uv.as_cupy(dtype).reshape(self.height // 2, self.width)
        args = (y, uv, rgb, np.int32(self.width), np.int32(self.height))
        if p016:
            args += (np.int32(self.config.PASSTHROUGH_PYNV_10BIT_SHIFT),)
        (self.p016_to_rgb if p016 else self.to_rgb)(self.grid, self.block, args)
        return rgb

    def nv12(self, rgb, index):
        import numpy as np

        out = self.ring[index % len(self.ring)]
        self.to_nv12(self.out_grid, self.block,
                     (rgb, out, np.int32(self.out_w), np.int32(self.out_h)))
        self.cp.cuda.get_current_stream().synchronize()
        return out


class FaceBeautyStage(_RgbStage):
    def __init__(self, width, height, *, settings=None, logger=None):
        from offline import face_beauty_engine as fb
        from offline.face_beauty_gpu import GpuFaceBeautyProcessor
        from utils.runtime_settings import get_face_beauty, FACE_BEAUTY_STRENGTH_KEYS

        super().__init__(width, height, settings=settings)
        live = (settings or {}).get("face_beauty") or get_face_beauty().to_dict()
        options = fb.preset_options(live["preset"] if live["preset"] in fb.PRESETS else fb.DEFAULT_PRESET,
                                   provider="trt", enhancer=str(self.config.FACE_BEAUTY_MODEL),
                                   detect_interval=self.config.FACE_BEAUTY_DETECT_INTERVAL)
        options.landmark_interval = self.config.FACE_BEAUTY_LANDMARK_INTERVAL
        options.max_faces = self.config.FACE_BEAUTY_MAX_FACES_VR if width >= 2 * height else self.config.FACE_BEAUTY_MAX_FACES_2D
        for key in FACE_BEAUTY_STRENGTH_KEYS:
            setattr(options, key, max(0.0, min(1.0, live[key] / 100.0)))
        self.processor = GpuFaceBeautyProcessor(options, log=logger.info if logger else print)
        self.processor.reset()

    def process(self, frame, index):
        rgb = self.rgb(frame)
        self.processor.process(rgb)
        return self.nv12(rgb, index)


class TwoDvrStage(_RgbStage):
    def __init__(self, width, height, *, settings=None, logger=None):
        from offline.player_depth import session_for
        from offline.player_stereo import PlayerStereo

        if width > 4096:
            raise RuntimeError("2D->3D source width exceeds 4096px")
        super().__init__(width, height, output_width=width * 2, settings=settings)
        strength = self.config.TWO_DVR_STRENGTH * self.config.TWO_DVR_EYE_DISTANCE_MM / 65.0
        self.renderer = PlayerStereo(width, height, session_for("trt", self.config.TWO_DVR_MODEL), strength=strength, cuda=True)
        self.previous_index = None

    def process(self, frame, index, *, source_index=None):
        position = index if source_index is None else source_index
        if self.previous_index is not None and position <= self.previous_index:
            self.renderer.reset()
        step = 1 if self.previous_index is None else max(1, position - self.previous_index)
        rgb = self.renderer.render(self.rgb(frame), frame_step=step)
        self.previous_index = position
        return self.nv12(rgb, index)


class RmStage(_RgbStage):
    def __init__(self, width, height, *, settings=None, logger=None):
        from pipeline.demosaic import GpuRmProcessor, get_shared_engines, WINDOW

        super().__init__(width, height, settings=settings)
        self.window = WINDOW
        self.processor = GpuRmProcessor(get_shared_engines(provider="trt", log=logger.info if logger else print),
                                        detect_interval=self.config.RM_DETECT_INTERVAL)

    def iter_process(self, frames):
        chunk = []
        for index, frame in frames:
            chunk.append((index, self.rgb(frame)))
            if len(chunk) == self.window:
                yield from self._chunk(chunk)
                chunk = []
        if chunk:
            yield from self._chunk(chunk)

    def _chunk(self, chunk):
        rgb = [item[1] for item in chunk]
        rgb += [rgb[-1]] * (self.window - len(rgb))
        output = self.processor.process_chunk(rgb, float(self.config.RM_CONF))
        for (index, _), result in zip(chunk, output):
            yield index, self.nv12(result, index)
