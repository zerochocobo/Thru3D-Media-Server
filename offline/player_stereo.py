"""Player 2D-to-3D pipeline shared by continuous playback, seek chunks and export."""
from pathlib import Path

import cv2
import numpy as np

from offline.player_depth import PlayerDepth, content_size
from offline.two_dvr_render import DEFAULT_FLAT_FOV_DEG, PROJECTION_FLAT_3D, make_projection_map, _sample_rgb_xy

STRETCH = "stretch"
LAYERED = "layered"
FILL_MODES = (STRETCH, LAYERED)


def _small_rgb(frame, size):
    w, h = size
    if max(frame.shape[1] / w, frame.shape[0] / h) < 1.5:
        return cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR)
    taps = cv2.resize(frame, (4*w, 4*h), interpolation=cv2.INTER_LINEAR)
    return cv2.resize(taps, size, interpolation=cv2.INTER_AREA)


def _stretch_cpu(frame, near, half_shift):
    h, w = frame.shape[:2]
    mh, mw = near.shape
    yy, xx = np.indices((h, w), dtype=np.float32)
    my = (yy + .5) * (mh/h) - .5
    eyes = []
    for k in (half_shift, -half_shift):
        a, b = xx - .65*k, xx + .35*k
        lo, hi = np.minimum(a, b), np.maximum(a, b)
        for _ in range(7):
            p = (lo + hi) * .5
            n = cv2.remap(near, (p+.5)*(mw/w)-.5, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            source_x = xx - (n.astype(np.float32)/255 - .35)*k
            above = p > source_x
            hi = np.where(above, p, hi)
            lo = np.where(above, lo, p)
        eyes.append(cv2.remap(frame, source_x, yy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE))
    return np.concatenate(eyes, axis=1)


class PlayerStereo:
    def __init__(self, width, height, session, *, mode=STRETCH, strength=0.5,
                 projection=PROJECTION_FLAT_3D, flat_fov=DEFAULT_FLAT_FOV_DEG, cuda=False):
        if mode not in FILL_MODES:
            raise ValueError(f"Unknown player stereo mode {mode}")
        self.width, self.height = width, height
        self.small_size = content_size(width, height, session.size)
        self.mode = mode
        self.shift = .0175 * min(2.5, max(0., strength))
        self.session = session
        self.depth = PlayerDepth(session, self.shift, mode == STRETCH)
        self.projection = None if projection == PROJECTION_FLAT_3D else make_projection_map(width, height, projection, flat_fov)
        self.out_w, self.out_h = ((2*width, height) if self.projection is None
                                  else (2*self.projection.out_w, self.projection.out_h))
        self.layered = None
        self.cuda = cuda
        if cuda:
            import cupy as cp
            code = Path(__file__).with_name("player_shaders").joinpath("stretch.cu").read_text(encoding="utf-8")
            module = cp.RawModule(code=code)
            self.downsample = module.get_function("model_rgb")
            self.warp = module.get_function("stretch_pair")
            mw, mh = self.small_size
            self.small_gpu = cp.empty((mh, mw, 3), cp.uint8)
            if mode == STRETCH:
                self._coeff_kernel = module.get_function("steady_coeff")
                self._smooth_kernel = module.get_function("steady_out")
                self.pair_gpu = cp.empty((height, 2*width, 3), cp.uint8)

    def _steady_gpu(self, depth, guide):
        import cupy as cp

        h, w = depth.shape
        grid = ((w+15)//16, (h+15)//16)
        guide = cp.asarray(guide)
        coeff = cp.empty((h, w, 2), cp.float64)
        result = cp.empty((h, w), cp.uint8)
        self._coeff_kernel(grid, (16, 16), (guide, cp.asarray(depth), np.int32(w), np.int32(h), coeff))
        self._smooth_kernel(grid, (16, 16), (guide, coeff, np.int32(w), np.int32(h), result))
        return result

    def reset(self):
        self.depth.close()
        self.depth = PlayerDepth(self.session, self.shift, self.mode == STRETCH)

    def close(self):
        self.depth.close()
        if self.layered is not None:
            self.layered.close()
            self.layered = None

    def prepare(self, frame, frame_step=1):
        if isinstance(frame, np.ndarray):
            small = _small_rgb(frame, self.small_size)
        else:
            w, h = self.small_size
            self.downsample(((w+15)//16, (h+15)//16), (16, 16),
                            (frame, np.int32(self.width), np.int32(self.height), self.small_gpu,
                             np.int32(w), np.int32(h)))
            small = self.small_gpu.get()
            if self.mode == STRETCH:
                return self.depth.prepare(small, frame_step, device_filter=self._steady_gpu)
        return self.depth.prepare(small, frame_step)

    def render_near(self, frame, near):
        device_frame = not isinstance(frame, np.ndarray)
        if self.cuda:
            import cupy as cp
        if self.mode == LAYERED:
            if self.layered is None:
                from offline.player_layered import LayeredFill
                self.layered = LayeredFill(self.width, self.height, self.small_size, self.shift)
            pair = self.layered.render(frame.get() if device_frame else frame, near)
        elif self.cuda:
            mw, mh = self.small_size
            self.warp(((2*self.width+15)//16, (self.height+15)//16), (16, 16),
                      (cp.asarray(frame), np.int32(self.width), np.int32(self.height), cp.asarray(near),
                       np.int32(mw), np.int32(mh), np.float32(self.width*self.shift*.5), self.pair_gpu))
            if device_frame and self.projection is None:
                return self.pair_gpu
            pair = self.pair_gpu.get()
        else:
            pair = _stretch_cpu(frame, near, self.width*self.shift*.5)
        if self.projection is not None:
            eyes = [_sample_rgb_xy(eye, self.projection) for eye in np.split(pair, 2, axis=1)]
            pair = np.concatenate(eyes, axis=1)
        return cp.asarray(pair) if device_frame else pair

    def render(self, frame, frame_step=1):
        return self.render_near(frame, self.prepare(frame, frame_step))
