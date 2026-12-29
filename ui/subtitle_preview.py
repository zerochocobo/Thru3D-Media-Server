"""Decode one preview frame and composite the same caption tiles as the server."""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image

from utils.ffprobe_json import run_ffprobe_json
from utils.subprocess_hidden import hidden_subprocess_kwargs

MAX_PREVIEW_WIDTH = 4096


def get_video_info(video_path: str) -> dict:
    data = run_ffprobe_json([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,codec_name:format=duration",
        "-of", "json", video_path,
    ], timeout=30)
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    return {
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "duration": float(fmt.get("duration") or 0.0),
        "codec": str(stream.get("codec_name") or ""),
    }


def extract_frame(video_path: str, seconds: int, info: dict) -> Image.Image:
    """Keep the whole raster so preview changes never need another video seek."""
    width, height = info["width"], info["height"]
    if width <= 0 or height <= 0:
        raise ValueError("Missing video dimensions")
    scale = min(1.0, MAX_PREVIEW_WIDTH / max(width, height))
    width = max(2, round(width * scale / 2) * 2)
    height = max(1, round(height * scale))
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", str(max(0, seconds)), "-noautorotate", "-i", video_path,
        "-map", "0:v:0", "-vf", f"scale={width}:{height}:flags=lanczos",
        "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45, **hidden_subprocess_kwargs())
    if result.returncode or len(result.stdout) != width * height * 3:
        raise RuntimeError(result.stderr.decode("utf-8", "replace").strip() or "No frame at selected time")
    return Image.frombytes("RGB", (width, height), result.stdout)


def load_source_frame(video_path: str, seconds: int, info: dict | None):
    from pipeline.subtitles import SubtitleRenderer

    info = info or get_video_info(video_path)
    frame = extract_frame(video_path, seconds, info)
    geometry = SubtitleRenderer.for_output(
        None, *frame.size, mode="green", source_stem=Path(video_path).stem,
        settings={"SUBTITLE_MODE": "auto", "SUBTITLE_V360": True},
    )
    original = frame.crop((0, 0, geometry.eye_width, frame.height)) if geometry.stereo else frame
    return info, frame, original, geometry.project, geometry.fisheye_fov


def generate_preview_image(frame: Image.Image, source_stem: str, text: str,
                           draft: dict, background_color: str) -> Image.Image:
    """Render the sample with the active SRT font, opacity, layout and stereo projection."""
    import config
    from pipeline.subtitles import SubtitleLine, SubtitleRenderer

    settings = {key.upper(): value for key, value in draft.items() if key.startswith("subtitle_")}
    color = draft.get("subtitle_color")
    settings.update(
        SUBTITLE_COLOR=config._rgb_hex(color, "FFFFFF") if color else None,
        SUBTITLE_OUTLINE_COLOR=config._rgb_hex(draft.get("subtitle_outline_color"), "000000"),
        COMPOSITE_BG_RGB=config._rgb_hex(background_color, "00FF00"),
    )
    renderer = SubtitleRenderer.for_output(
        None, *frame.size, mode="green", source_stem=source_stem, settings=settings,
    )
    overlay = renderer._render_text_overlay((SubtitleLine(text),))
    preview = frame.copy()
    for rgba, left, top in renderer.positioned_overlays(overlay):
        patch = Image.fromarray(rgba)
        preview.paste(patch, (left, top), patch)
    return preview
