"""Final-raster subtitle blending for live, seek and six-block alpha video."""
from __future__ import annotations

from functools import lru_cache

import numpy as np

from pipeline.subtitles import SubtitleRenderer


@lru_cache(maxsize=1)
def _kernel():
    import cupy as cp

    return cp.RawKernel(r"""
    __device__ bool is_alpha_layout_pixel(
        int x, int y,
        int out_w, int out_h,
        int alpha_w, int alpha_h
    ) {
        int half_w = alpha_w >> 1;
        int half_h = alpha_h >> 1;
        int quarter_w = alpha_w >> 2;
        int x_topleft = (out_w >> 1) - (half_w >> 1);
        int y_bottomleft = out_h - half_h;
        int x2_topleft = out_w - quarter_w;
        int y2_topleft = out_h - half_h;

        if (x >= x_topleft && x < x_topleft + half_w && y >= y_bottomleft && y < y_bottomleft + half_h) return true;
        if (x >= x_topleft && x < x_topleft + half_w && y >= 0 && y < half_h) return true;
        if (x >= x2_topleft && x < x2_topleft + quarter_w && y >= y2_topleft && y < y2_topleft + half_h) return true;
        if (x >= 0 && x < quarter_w && y >= y_bottomleft && y < y_bottomleft + half_h) return true;
        if (x >= x2_topleft && x < x2_topleft + half_w && y >= 0 && y < half_h) return true;
        if (x >= 0 && x < quarter_w && y >= 0 && y < half_h) return true;
        return false;
    }

    // Each thread owns a complete NV12 chroma cell. Align in frame space,
    // even when the cropped RGBA tile starts on an odd row or column.
    extern "C" __global__ void blend_tile(
        unsigned char* frame, unsigned char* mask, const unsigned char* rgba,
        int w, int h, int tw, int th, int left, int top, int aw, int ah)
    {
        int bx = (left & ~1) + 2 * (blockDim.x * blockIdx.x + threadIdx.x);
        int by = (top & ~1) + 2 * (blockDim.y * blockIdx.y + threadIdx.y);
        if (bx >= left + tw || by >= top + th || bx + 1 >= w || by + 1 >= h) return;
        float sum_a = 0.f, sum_u = 0.f, sum_v = 0.f;
        for (int dy = 0; dy < 2; ++dy) for (int dx = 0; dx < 2; ++dx) {
            int x = bx + dx, y = by + dy, ox = x - left, oy = y - top;
            if (ox < 0 || oy < 0 || ox >= tw || oy >= th) continue;
            if (aw && is_alpha_layout_pixel(x, y, w, h, aw, ah)) continue;
            const unsigned char* c = rgba + 4 * (oy * tw + ox);
            if (!c[3]) continue;
            int i = y*w + x;
            float a = c[3] / 255.f;
            if (aw) {
                // Straight-alpha source over, as in projected_subtitles.gdshaderinc.
                float coverage = a + (1.f - a) * mask[i] / 255.f;
                mask[i] = (unsigned char)(coverage * 255.f + .5f);
                a /= coverage;
            }
            float yy = 16.f + (65.738f*c[0] + 129.057f*c[1] + 25.064f*c[2])/256.f;
            frame[i] = (unsigned char)(frame[i]*(1.f-a) + yy*a + .5f);
            sum_a += a;
            sum_u += a * (128.f + (-37.945f*c[0] - 74.494f*c[1] + 112.439f*c[2])/256.f);
            sum_v += a * (128.f + (112.439f*c[0] - 94.154f*c[1] - 18.285f*c[2])/256.f);
        }
        if (sum_a <= 0.f) return;
        int uv = w*h + (by/2)*w + bx;
        frame[uv] = (unsigned char)(frame[uv]*(1.f-sum_a*.25f) + sum_u*.25f + .5f);
        frame[uv+1] = (unsigned char)(frame[uv+1]*(1.f-sum_a*.25f) + sum_v*.25f + .5f);
    }
    """, "blend_tile")


def blend_tiles(frame, tiles, w, h, *, mask=None, layout=(0, 0)):
    import cupy as cp

    for rgba, x, y in tiles:
        th, tw = rgba.shape[:2]
        if not tw or not th:
            continue
        if x < 0 or y < 0 or x+tw > w or y+th > h or rgba.shape != (th, tw, 4) or rgba.dtype != np.uint8:
            raise ValueError("Subtitle tile outside the video raster or not RGBA8")
        grid = ((tw + (x & 1) + 31)//32, (th + (y & 1) + 31)//32)
        args = tuple(map(np.int32, (w, h, tw, th, x, y, *layout)))
        _kernel()(grid, (16, 16), (frame, mask if mask is not None else frame, cp.asarray(rgba), *args))


class GpuSubtitleOverlay:
    def _subtitle_overlay_for_time(self, renderer: SubtitleRenderer | None, pts_sec: float):
        return renderer.overlay_for_time(pts_sec) if renderer and renderer.enabled else None

    def _subtitle_overlay_positions(self, out_nv12, renderer: SubtitleRenderer, overlay):
        return renderer.positioned_overlays(overlay)

    def _apply_subtitle_overlay(self, out_nv12, renderer: SubtitleRenderer | None, pts_sec: float) -> None:
        overlay = self._subtitle_overlay_for_time(renderer, pts_sec)
        if renderer is None or overlay is None:
            return
        import cupy as cp

        h, w = int(out_nv12.shape[0] * 2 // 3), int(out_nv12.shape[1])
        blend_tiles(out_nv12, renderer.positioned_overlays(overlay), w, h)
        cp.cuda.get_current_stream().synchronize()
