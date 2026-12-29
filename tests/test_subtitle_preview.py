from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from pipeline.subtitles import SubtitleRenderer
from ui.subtitle_preview import extract_frame, generate_preview_image, load_source_frame


def test_zero_subtitle_settings_survive_server_launch():
    from ui.settings import DEFAULTS, Settings

    settings = Settings.__new__(Settings)
    settings.data = dict(DEFAULTS, subtitle_alpha=0., subtitle_margin_v_scale=0., subtitle_outline_scale=0.)
    env = settings.server_env()
    for name in ("PT_SUBTITLE_ALPHA", "PT_SUBTITLE_MARGIN_V_SCALE", "PT_SUBTITLE_OUTLINE_SCALE"):
        assert float(env[name]) == 0.


@pytest.mark.parametrize("stem,size,mode,direction", [
    ("movie", (640, 360), "auto", "horizontal_bottom"),
    ("movie", (1024, 512), "auto", "horizontal_middle"),
    ("movie_LR_FISHEYE190", (1024, 512), "dual", "vertical_middle"),
    ("movie_F180", (1024, 512), "right", "horizontal_top"),
])
def test_preview_pixels_match_server_srt_tiles(tmp_path, stem, size, mode, direction):
    srt = tmp_path / "movie.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
    draft = dict(subtitle_direction=direction, subtitle_mode=mode, subtitle_distance_m=2,
                 subtitle_yaw=15, subtitle_pitch=12, subtitle_fov=75, subtitle_alpha=0.7,
                 subtitle_v360=True, subtitle_color="", subtitle_outline_color="001234")
    frame = Image.new("RGB", size)
    preview = generate_preview_image(frame, stem, "Hello", draft, "00FF00")
    assert frame.getbbox() is None
    assert preview.getbbox() is not None
    settings = {k.upper(): v for k, v in draft.items()}
    settings.update(SUBTITLE_COLOR=None, SUBTITLE_OUTLINE_COLOR=(0, 18, 52), COMPOSITE_BG_RGB=(0, 255, 0))
    renderer = SubtitleRenderer.for_output(srt, *size, mode="green", source_stem=stem, settings=settings)
    expected = frame.copy()
    for rgba, x, y in renderer.positioned_overlays(renderer.overlay_for_time(0.25)):
        tile = Image.fromarray(rgba)
        expected.paste(tile, (x, y), tile)
    assert preview.tobytes() == expected.tobytes()


@pytest.mark.parametrize("path,width,left_width,lens", [
    ("flat.mp4", 640, 640, 0),
    ("movie.mp4", 720, 360, 0),
    ("clip_FISHEYE190.mp4", 720, 360, 190),
])
def test_decode_in_memory_once_and_only_crop_stereo_sources(path, width, left_width, lens):
    info = dict(width=width, height=360)
    raw = bytes(width * 360 * 3)
    with patch("ui.subtitle_preview.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=raw)) as run:
        _, frame, original, project, actual_lens = load_source_frame(path, 0, info)
        assert original.size == (left_width, 360)
        assert project == (left_width < width)
        assert actual_lens == lens
        generate_preview_image(frame, "movie", "Test", {"subtitle_mode": "auto"}, "00FF00")
        run.assert_called_once()
        assert run.call_args.args[0][-1] == "pipe:1"


def test_missing_frame_does_not_reuse_previous_decode():
    result = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    with patch("ui.subtitle_preview.subprocess.run", return_value=result):
        with pytest.raises(RuntimeError, match="No frame"):
            extract_frame("movie.mp4", 10, dict(width=1280, height=720))
