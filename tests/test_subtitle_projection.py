"""Checks in actual output pixels, without relying on a headset or user settings."""
import math
import os
from pathlib import Path

import numpy as np
import pytest

from pipeline.pynv_stream import _stream_subtitles
from pipeline.subtitle_projection import IPD_METERS, project_eye, selection_angles
from pipeline.subtitles import SubtitleLine, SubtitleRenderer


def _renderer(mode="green", stem="film", size=(2048, 1024), **settings):
    return SubtitleRenderer.for_output(
        None, *size, mode=mode, source_stem=stem,
        settings={"SUBTITLE_MODE": "auto", "SUBTITLE_V360": True, "SUBTITLE_DIRECTION": "horizontal_middle",
                  "SUBTITLE_YAW": 0., "SUBTITLE_PITCH": 0., "SUBTITLE_FOV": 60., **settings})


def _centre(tile):
    rgba, x, y = tile
    ys, xs = np.indices(rgba.shape[:2])
    weights = rgba[..., 3]
    return (x+.5 + np.average(xs, weights=weights), y+.5 + np.average(ys, weights=weights))


_CJK = Path("C:/Windows/Fonts/msyh.ttc")


@pytest.mark.skipif(not _CJK.is_file(), reason="Windows CJK glyph metrics")
def test_outline_does_not_force_extra_wrap_in_existing_caption():
    r = _renderer(SUBTITLE_FONT=str(_CJK), SUBTITLE_FONT_SCALE=40/1024, SUBTITLE_OUTLINE_SCALE=.08)
    short = r._render_text_overlay((SubtitleLine("字"),))[0]
    full = r._render_text_overlay((SubtitleLine("字" * 22),))[0]
    assert full.shape[0] == short.shape[0]
    assert full.shape[1] >= 22 * 40
    assert not np.any(full[:, [0, -1], 3])


@pytest.mark.skipif(not _CJK.is_file(), reason="Windows CJK glyph metrics")
@pytest.mark.parametrize("stem", ["movie_LR_180", "movie_FISHEYE190"])
def test_binocular_cue_changes_through_viewer_rays(stem, monkeypatch):
    # VRPassthroughPlayer 3145d50c2. Compare in the viewer, since raw fisheye
    # and equirectangular pixels have different scales away from the centre.
    import cv2
    from PIL import Image

    def renderer(pixels):
        return _renderer(stem=stem, SUBTITLE_DISTANCE_M=1.5, SUBTITLE_FONT=str(_CJK),
                         SUBTITLE_FONT_SCALE=pixels/1024, SUBTITLE_OUTLINE_SCALE=.08, SUBTITLE_ALPHA=1.)

    r = renderer(80)
    y, x = np.indices((720, 1280), dtype=np.float32)
    x, y = (x + .5 - 640) / 360, (y + .5 - 360) / 360
    if r.fisheye_fov:
        radius = np.hypot(x, y)
        factor = np.arctan(radius) / radius / math.radians(r.fisheye_fov)
        u, v = x * factor, y * factor
    else:
        u, v = np.arctan(x) / math.pi, np.arctan2(y, np.hypot(1, x)) / math.pi
    mx, my = (u + .5) * 1024 - .5, (v + .5) * 1024 - .5

    def centre(tile, slot):
        rgba, left, top = tile
        alpha = cv2.remap(rgba[..., 3], mx - (left - slot * 1024), my - top, cv2.INTER_LINEAR)
        m = cv2.moments(alpha)
        return np.array([m["m10"], m["m01"]]) / m["m00"]

    def no_resize(*args, **kwargs):
        pytest.fail("Do not resize the rasterized horizontal caption")

    def check_pair(render, lines):
        overlay = render._render_text_overlay(lines)
        assert 0 < overlay[0].shape[0] <= render.eye_height
        tiles = render.positioned_overlays(overlay)
        assert len(tiles) == 2
        dx, dy = centre(tiles[0], 0) - centre(tiles[1], 1)
        assert dx == pytest.approx(360 * IPD_METERS / 1.5, abs=.9)
        assert abs(dy) < .4
        return tiles

    monkeypatch.setattr(Image.Image, "resize", no_resize)
    first = "第一句"
    for i, text in enumerate([first, "左眼和右眼", "第一行\nSecond line", "连续长句" * 16, first,
                              "字幕测试", "A longer line of text", "第一行\n" * 18 + "末行", first, "最后一句"]):
        # Use ASS's explicit font size to change just this cue to 46 px.
        lines = tuple(SubtitleLine(line, font_size=46 if i == 7 else None) for line in text.splitlines())
        tiles = check_pair(r, lines)
        if i == 0:
            baseline = tiles
        elif text == first:
            for (pixels, x0, y0), (ref, x1, y1) in zip(tiles, baseline):
                assert (x0, y0) == (x1, y1)
                np.testing.assert_array_equal(pixels, ref)

    # 39, 40, 42 and 43 px exceeded the vertical tolerance with the old
    # sampling path. Change the actual default font and outline together.
    for pixels in (39, 40, 42, 43, 46):
        lines = (SubtitleLine("第一行"),) * 18 + (SubtitleLine("末行"),)
        check_pair(renderer(pixels), lines)


@pytest.mark.parametrize("lens", [0, 180, 190, 220])
@pytest.mark.parametrize("yaw,pitch", [(0, 0), (30, 24), (-41, -16)])
def test_both_eye_rays_hit_one_physical_caption(lens, yaw, pitch):
    # At 25 cm the wrong constant shift of the right image is very apparent.
    size, distance = 1024, .25
    patch = (np.full((24, 24, 4), 255, np.uint8), 500, 500)
    y, p = map(math.radians, (yaw, pitch))
    for eye_x in (-IPD_METERS/2, IPD_METERS/2):
        tile = project_eye(patch, (size, size), eye_x=eye_x, distance=distance,
                           fov=70, yaw=yaw, pitch=pitch, fisheye_fov=lens)
        cx, cy = _centre(tile)
        a, b, _ = selection_angles(cx/size, cy/size, .15, lens)
        x, v, z = distance*math.cos(p)*math.sin(y)-eye_x, distance*math.sin(p), distance*math.cos(p)*math.cos(y)
        assert a == pytest.approx(math.degrees(math.atan2(x, z)), abs=.2)
        assert b == pytest.approx(math.degrees(math.atan2(v, math.hypot(x, z))), abs=.2)


@pytest.mark.parametrize("mode,stem,size,stereo,lens,project", [
    ("green", "plain", (3840, 2160), False, 0, False),
    ("two_dvr", "flat", (2560, 720), True, 0, False),
    ("green", "movie_LR_180", (1440, 720), True, 0, True),
    ("green", "movie_LR_180", (1920, 1080), True, 0, True),
    ("green", "movie_3D_LR_Screen", (3840, 1080), True, 0, False),
    ("rm", "movie [HSBS]", (1920, 1080), True, 0, False),
    ("face_beauty", "film.SBS.Screen", (1440, 720), True, 0, False),
    ("green", "movie_2D", (1440, 720), False, 0, False),
    ("green", "movie_3D_TB", (1440, 720), False, 0, False),
    ("green", "movie_FISHEYE190", (1440, 720), True, 190, True),
    ("alpha", "movie_FISHEYE190", (1440, 720), True, 180, True),
    ("alpha_flat", "flat", (1440, 720), True, 0, False),
])
def test_geometry_uses_the_output_not_frame_width(mode, stem, size, stereo, lens, project):
    renderer = _renderer(mode, stem, size)
    assert (renderer.stereo, renderer.fisheye_fov, renderer.project) == (stereo, lens, project)
    tile = renderer._render_text_overlay((SubtitleLine("Descending glyphs jyqp"),))
    layers = renderer.positioned_overlays(tile)
    assert len(layers) == (2 if stereo else 1)
    for eye, (rgba, x, y) in enumerate(layers):
        assert eye*renderer.eye_width <= x <= (eye+1)*renderer.eye_width - rgba.shape[1]
        assert 0 <= y <= size[1] - rgba.shape[0]
        assert np.any(rgba[..., 3])
    assert renderer.positioned_overlays(tile) is layers


def test_rl_swaps_eyes_without_swapping_physical_disparity():
    renderer = _renderer(stem="movie_RL_180", SUBTITLE_DISTANCE_M=.3)
    left, right = renderer.positioned_overlays(renderer._render_text_overlay((SubtitleLine("A"),)))
    assert _centre(left)[0] - renderer.eye_width > _centre(right)[0] > 0


@pytest.mark.parametrize("direction", ["horizontal_bottom", "horizontal_top", "vertical_left", "vertical_right"])
def test_flat_alpha_text_stays_clear_of_six_mask_blocks(direction):
    renderer = _renderer("alpha_flat", SUBTITLE_DIRECTION=direction,
                         SUBTITLE_DISTANCE_M=.1, SUBTITLE_MARGIN_V_SCALE=0)
    tiles = renderer.positioned_overlays(renderer._render_text_overlay((SubtitleLine("字幕" * 10),)))
    assert len(tiles) == 2
    for i, (rgba, x, y) in enumerate(tiles):
        ys, xs = np.nonzero(rgba[..., 3])
        assert xs.size
        xs, ys = xs + x - 1024 * i, ys + y
        assert not np.any(((xs < 205) | (xs >= 819)) & ((ys < 205) | (ys >= 819)))


def test_cue_overlaps_restore_earlier_line_and_support_reverse_seek(tmp_path):
    sub = tmp_path / "clip.srt"
    sub.write_text("1\n00:00:00,000 --> 00:00:04,000\nA\n\n2\n00:00:01,000 --> 00:00:02,000\nB\n",
                   encoding="utf-16")
    renderer = SubtitleRenderer(sub, 1280, 720, blocking=True)
    for t, text in [(0, "A"), (1, "A\nB"), (2, "A"), (4, ""), (1.5, "A\nB")]:
        assert renderer.text_at(t) == text
        assert (renderer.overlay_for_time(t) is not None) == bool(text)


@pytest.mark.parametrize("play_res,size", [("1e999", "20"), ("100", "1e999"), ("1", "1e200")])
def test_extreme_ass_styles_and_oversize_cues_do_not_break_next_caption(tmp_path, play_res, size):
    sub = tmp_path / "clip.ass"
    sub.write_text(
        f"PlayResY: {play_res}\n[V4+ Styles]\nFormat: Name, Fontsize, PrimaryColour, OutlineColour\n"
        f"Style: Big,{size},&HFFFFFF,&H000000\n[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        "Dialogue: 0,0:00:00.00,0:00:01.00,Big,,0,0,0,," + ("A" * 5000) + "\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Big,,0,0,0,,OK\n", encoding="utf-8")
    renderer = SubtitleRenderer.for_output(sub, 1440, 720, mode="green", source_stem="clip")
    assert renderer.overlay_for_time(0.) is None
    assert renderer.positioned_overlays((np.ones((33000, 2, 4), np.uint8), 0, 0)) == []
    assert len(renderer.positioned_overlays(renderer.overlay_for_time(1.))) == 2


@pytest.mark.parametrize("mode", ["left", "right", "dual", "mono", "auto"])
def test_live_and_seek_burn_same_first_frame_and_respect_eye_override(tmp_path, monkeypatch, mode):
    video = tmp_path / "clip.mp4"
    sub = video.with_suffix(".srt")
    sub.write_text("1\n00:00:00,000 --> 00:00:01,000\nFirst frame\n", encoding="utf-8")
    monkeypatch.setattr("pipeline.pynv_stream.find_subtitle_for_video", lambda _: sub)
    monkeypatch.setattr("config.SUBTITLE_MODE", mode)
    live = _stream_subtitles(video, "two_dvr", 2560, 720)
    seek = _stream_subtitles(video, "two_dvr", 2560, 720, {"subtitle": (str(sub), 0, 0)})
    expected = 2 if mode in ("dual", "auto") else 1
    layers = live.positioned_overlays(live.overlay_for_time(0.))
    pinned = seek.positioned_overlays(seek.overlay_for_time(0.))
    assert len(layers) == len(pinned) == expected
    for i, ((rgba, x, y), (pixels, sx, sy)) in enumerate(zip(layers, pinned)):
        assert (x, y) == (sx, sy)
        np.testing.assert_array_equal(rgba, pixels)
        if mode != "mono":
            eye = 1 if mode == "right" else i
            assert 1280*eye <= x <= 1280*(eye+1) - rgba.shape[1]
    assert live.overlay_for_time(1.) is None


def test_odd_origin_alpha_and_nonprojected_eye_boundary():
    renderer = _renderer("two_dvr", size=(1280, 360), SUBTITLE_DISTANCE_M=.1)
    for i, (rgba, x, y) in enumerate(renderer.positioned_overlays((np.ones((18, 640, 4), np.uint8), 0, 21))):
        assert i*640 <= x and x+rgba.shape[1] <= (i+1)*640
        assert y == 21 and rgba.flags.c_contiguous


def test_premultiplied_sampling_prevents_black_edges():
    rgba = np.zeros((100, 120, 4), np.uint8)
    rgba[3:-3, 4:-4] = (255, 80, 0, 200)
    tile, _, _ = project_eye((rgba, 430, 420), (1024, 1024), eye_x=0, distance=2, fov=85, yaw=32, pitch=16)
    edge = (tile[..., 3] > 0) & (tile[..., 3] < 200)
    assert edge.any()
    assert np.all(tile[edge, :3] == (255, 80, 0))


@pytest.mark.skipif(os.environ.get("PT_RUN_CUDA_TESTS") != "1", reason="requires CUDA")
def test_nv12_odd_tile_updates_four_chroma_cells_and_composes_mask():
    import cupy as cp
    from pipeline.gpu_subtitles import blend_tiles

    frame = cp.full((24, 32), 128, cp.uint8)
    frame[:16] = 16
    tile = np.full((2, 2, 4), [255, 0, 0, 128], np.uint8)
    mask = cp.full((16, 32), 128, cp.uint8)
    blend_tiles(frame, [(tile, 5, 7)], 32, 16, mask=mask, layout=(12, 6))
    pixels = frame.get()
    assert np.all(mask.get()[7:9, 5:7] == 192)
    assert np.all(pixels[7:9, 5:7] == 60)
    assert (pixels[:16] != 16).sum() == 4
    assert (pixels[16:] != 128).sum() == 8
    assert np.all(pixels[19:21, 5:9:2] > 128)
    before = pixels.copy()
    blend_tiles(frame, [(tile, 0, 0)], 32, 16, mask=mask, layout=(12, 6))
    np.testing.assert_array_equal(frame.get(), before)


@pytest.mark.skipif(os.environ.get("PT_RUN_CUDA_TESTS") != "1", reason="requires CUDA")
@pytest.mark.parametrize("lens", [0., 190.])
def test_alpha_packed_video_uses_final_lens_for_both_glyphs_and_mask(lens):
    from types import SimpleNamespace

    import cupy as cp
    from pipeline.alpha_packer import AlphaPacker

    w, h = 1440, 720
    src = cp.full((h*3//2, w), 128, cp.uint8)
    src[:h] = 16
    dummy = cp.zeros(1, cp.uint8)
    matter = SimpleNamespace(
        _g_frame=src,
        _ensure_dev_nv12_out=lambda h, w: cp.empty_like(src),
        light_match_kernel_args=lambda: (dummy, dummy, np.int32(1)),
    )
    packer = AlphaPacker(matter, src_fisheye_fov=lens)
    renderer = _renderer("alpha", size=(w, h), SUBTITLE_YAW=26, SUBTITLE_PITCH=14,
                         SUBTITLE_COLOR=(255, 255, 255), SUBTITLE_ALPHA=1.)
    tiles = renderer.positioned_overlays(renderer._render_text_overlay((SubtitleLine("Test text"),)))
    assert len(tiles) == 2
    packed = packer.pack_uploaded(cp.zeros((32, 64), cp.float32), h, w, subtitle_overlay=tiles)
    expected = np.zeros((h, w), np.uint8)
    for rgba, x, y in tiles:
        expected[y:y+rgba.shape[0], x:x+rgba.shape[1]] = rgba[..., 3]
    np.testing.assert_array_equal(packer._g_fisheye_alpha.get(), expected)
    assert packed[:h].get()[expected > 220].max() >= 230
