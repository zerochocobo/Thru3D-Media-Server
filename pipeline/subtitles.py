"""Runtime subtitle parsing/rendering for burned-in PyNv output."""

from __future__ import annotations

import bisect
import concurrent.futures
import itertools
import math
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import config
from media_library import safe_resolve_path
from pipeline.subtitle_projection import IPD_METERS, project_eye
from utils.vr_naming import is_half_equirectangular_source, subtitle_geometry
from utils.logger import get
from utils.subtitles import subtitle_output_enabled

log = get("subtitles")


_TAG_RE = re.compile(r"\{[^}]*\}")
_SRT_TIME_RE = re.compile(
    r"(\d{1,6}):(\d{2}):(\d{2})[,.](\d+)\s*-->\s*(\d{1,6}):(\d{2}):(\d{2})[,.](\d+)"
)
_PROJECT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="subtitle-v360")


@dataclass(frozen=True)
class SubtitleCue:
    start: float
    end: float
    text: str
    lines: tuple["SubtitleLine", ...] = ()


@dataclass(frozen=True)
class SubtitleLine:
    text: str
    primary_color: tuple[int, int, int] | None = None
    outline_color: tuple[int, int, int] | None = None
    font_size: int | None = None
    play_res_y: int = 0


def _canvas(width: int, height: int) -> Image.Image:
    # Reject implausible cues before allocating a PIL image or a float remap.
    if max(width, height) >= 32767 or width * height > 8_388_608:
        raise ValueError("subtitle exceeds overlay size limit")
    return Image.new("RGBA", (max(1, width), max(1, height)))


def find_subtitle_for_video(video_path: Path) -> Path | None:
    if not subtitle_output_enabled():
        return None
    seen: set[Path] = set()
    tried: list[Path] = []
    for ext in config.SUBTITLE_EXTS:
        candidate = video_path.parent / f"{video_path.stem}{ext}"
        tried.append(candidate)
        resolved = safe_resolve_path(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_file():
            log.info("subtitle matched: video=%s subtitle=%s", video_path, candidate)
            return candidate
    log.info(
        "subtitle not found: video=%s tried=%s",
        video_path,
        [str(path) for path in tried],
    )
    return None


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "cp932", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _srt_timestamp_to_sec(match: re.Match[str], offset: int) -> float:
    hours = int(match.group(offset))
    minutes = int(match.group(offset + 1))
    seconds = int(match.group(offset + 2))
    frac = match.group(offset + 3)
    millis = int((frac + "000")[:3])
    return hours * 3600.0 + minutes * 60.0 + seconds + millis / 1000.0


def _ass_time_to_sec(value: str) -> float:
    main, _, frac = value.strip().partition(".")
    parts = [int(p) for p in main.split(":")]
    if len(parts) != 3:
        raise ValueError(f"invalid ASS time {value!r}")
    centis = int((frac + "00")[:2]) if frac else 0
    return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2] + centis / 100.0


def _clean_ass_text(text: str) -> str:
    text = text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
    text = _TAG_RE.sub("", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def _parse_ass_color(value: str) -> tuple[int, int, int] | None:
    text = str(value or "").strip()
    match = re.search(r"&H([0-9A-Fa-f]{6,8})", text)
    if not match:
        return None
    hex_text = match.group(1)[-6:]
    try:
        b = int(hex_text[0:2], 16)
        g = int(hex_text[2:4], 16)
        r = int(hex_text[4:6], 16)
    except ValueError:
        return None
    return r, g, b


def _subtitle_color(settings=config) -> tuple[int, int, int]:
    if settings.SUBTITLE_COLOR is not None:
        return settings.SUBTITLE_COLOR
    r, g, b = settings.COMPOSITE_BG_RGB
    return 255 - int(r), 255 - int(g), 255 - int(b)


def _parse_srt(path: Path) -> list[SubtitleCue]:
    text = _read_text(path).replace("\r\n", "\n").replace("\r", "\n")
    cues: list[SubtitleCue] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip("\ufeff") for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        time_index = 0
        if "-->" not in lines[0] and len(lines) > 1:
            time_index = 1
        if time_index >= len(lines):
            continue
        match = _SRT_TIME_RE.search(lines[time_index])
        if not match:
            continue
        body = "\n".join(lines[time_index + 1 :]).strip()
        if not body:
            continue
        clean_lines = [
            _TAG_RE.sub("", line).strip()
            for line in body.splitlines()
            if _TAG_RE.sub("", line).strip()
        ]
        clean_text = "\n".join(clean_lines).strip()
        if not clean_text:
            continue
        cues.append(
            SubtitleCue(
                _srt_timestamp_to_sec(match, 1),
                _srt_timestamp_to_sec(match, 5),
                clean_text,
                tuple(SubtitleLine(line) for line in clean_lines),
            )
        )
    return sorted(cues, key=lambda cue: cue.start)


def _parse_ass(path: Path) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    in_events = False
    in_styles = False
    fields: list[str] = []
    text_index = 9
    start_index = 1
    end_index = 2
    style_index = 3
    style_fields: list[str] = []
    style_name_index = 0
    style_fontsize_index = 2
    style_primary_index = 3
    style_outline_index = 5
    play_res_y = 0
    style_info: dict[str, tuple[tuple[int, int, int] | None, tuple[int, int, int] | None, int | None]] = {}
    for line in _read_text(path).splitlines():
        stripped = line.strip()
        lower = stripped.lower()
        if lower.startswith("playresy:"):
            try:
                play_res_y = int(float(stripped.split(":", 1)[1].strip()))
            except (ValueError, OverflowError):
                play_res_y = 0
            continue
        if lower == "[v4+ styles]":
            in_styles = True
            in_events = False
            continue
        if lower == "[events]":
            in_events = True
            in_styles = False
            continue
        if stripped.startswith("[") and lower not in {"[events]", "[v4+ styles]"}:
            in_events = False
            in_styles = False
            continue
        if in_styles and lower.startswith("format:"):
            style_fields = [part.strip().lower() for part in stripped.split(":", 1)[1].split(",")]
            style_name_index = style_fields.index("name") if "name" in style_fields else 0
            style_fontsize_index = style_fields.index("fontsize") if "fontsize" in style_fields else 2
            style_primary_index = style_fields.index("primarycolour") if "primarycolour" in style_fields else 3
            style_outline_index = style_fields.index("outlinecolour") if "outlinecolour" in style_fields else 5
            continue
        if in_styles and lower.startswith("style:"):
            parts = line.split(":", 1)[1].split(",")
            if len(parts) <= max(style_name_index, style_fontsize_index, style_primary_index, style_outline_index):
                continue
            try:
                font_size = int(round(float(parts[style_fontsize_index])))
            except (ValueError, OverflowError):
                font_size = None
            style_info[parts[style_name_index].strip().lower()] = (
                _parse_ass_color(parts[style_primary_index]),
                _parse_ass_color(parts[style_outline_index]),
                font_size,
            )
            continue
        if not in_events:
            continue
        if lower.startswith("format:"):
            fields = [part.strip().lower() for part in stripped.split(":", 1)[1].split(",")]
            text_index = fields.index("text") if "text" in fields else 9
            start_index = fields.index("start") if "start" in fields else 1
            end_index = fields.index("end") if "end" in fields else 2
            style_index = fields.index("style") if "style" in fields else 3
            continue
        if not lower.startswith("dialogue:"):
            continue
        payload = line.split(":", 1)[1]
        max_splits = max(len(fields) - 1, text_index, 9)
        parts = payload.split(",", max_splits)
        if len(parts) <= max(text_index, start_index, end_index, style_index):
            continue
        text = _clean_ass_text(parts[text_index])
        if not text:
            continue
        try:
            style_name = parts[style_index].strip().lower()
            primary, outline, font_size = style_info.get(style_name, (None, None, None))
            cues.append(
                SubtitleCue(
                    _ass_time_to_sec(parts[start_index]),
                    _ass_time_to_sec(parts[end_index]),
                    text,
                    (SubtitleLine(text, primary, outline, font_size if play_res_y > 0 else None, play_res_y),),
                )
            )
        except (ValueError, OverflowError):
            continue
    return _merge_same_time_cues(cues)


def _merge_same_time_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    grouped: dict[tuple[int, int], list[SubtitleLine]] = {}
    order: list[tuple[int, int]] = []
    times: dict[tuple[int, int], tuple[float, float]] = {}
    for cue in sorted(cues, key=lambda item: (item.start, item.end)):
        key = (int(round(cue.start * 1000)), int(round(cue.end * 1000)))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
            times[key] = (cue.start, cue.end)
        lines = cue.lines or (SubtitleLine(cue.text),)
        existing_texts = {line.text for line in grouped[key]}
        for line in lines:
            if line.text not in existing_texts:
                grouped[key].append(line)
                existing_texts.add(line.text)
    return [
        SubtitleCue(times[key][0], times[key][1], "\n".join(line.text for line in grouped[key]), tuple(grouped[key]))
        for key in order
    ]


class SubtitleRenderer:
    @classmethod
    def for_output(cls, path, width, height, *, mode, source_stem, settings=None):
        """Resolve geometry once, on the final video raster, before alpha mask packing."""
        if mode == "alpha":
            stereo, panorama, lens, swap = True, True, 180., False
        elif mode in {"two_dvr", "alpha_flat"}:
            stereo, panorama, lens, swap = True, False, 0., False
        else:
            stereo, panorama, lens, swap = subtitle_geometry(source_stem, width, height)
        return cls(path, width, height, stereo=stereo, settings=settings,
                   blocking=True, panorama=panorama, fisheye_fov=lens,
                   packed_flat=mode == "alpha_flat", swap_eyes=swap)

    def __init__(self, path: Path | None, video_width: int, video_height: int, *,
                 stereo: bool | None = None, settings: dict | None = None,
                 blocking: bool = False, panorama: bool | None = None, fisheye_fov=0.,
                 packed_flat=False, swap_eyes=False):
        self.config = SimpleNamespace(**(vars(config) | (settings or {})))
        self.blocking = blocking
        self.path = path
        self.video_width = int(video_width)
        self.video_height = int(video_height)
        mode = str(self.config.SUBTITLE_MODE or "auto").lower()
        if stereo is None:
            stereo = is_half_equirectangular_source(video_width, video_height)
        self.stereo = mode in {"dual", "left", "right"} or (mode == "auto" and stereo)
        self.mode = ("dual" if self.stereo else "mono") if mode == "auto" else mode
        self.eye_width = self.video_width // 2 if self.stereo else self.video_width
        self.eye_height = self.video_height
        self.fisheye_fov = fisheye_fov
        self.packed_flat = packed_flat
        self.swap_eyes = self.stereo and swap_eyes
        self.project = self.stereo and self.config.SUBTITLE_V360 and (stereo if panorama is None else panorama)
        self._last_overlay = None
        self._positions = []
        self.cues = [] if path is None else (
            _parse_ass(path) if path.suffix.lower() in (".ass", ".ssa") else _parse_srt(path))
        self.starts = [cue.start for cue in self.cues]
        self._max_ends = list(itertools.accumulate((cue.end for cue in self.cues), max))
        self._cache: dict[tuple, tuple[np.ndarray, int, int] | None] = {}
        self._pending: dict[tuple, concurrent.futures.Future] = {}
        self._lock = threading.Lock()
        self._font = self._load_font()
        self._font_cache: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {
            int(getattr(self._font, "size", 24)): self._font
        }
        log.info("subtitle loaded: %s cues=%d mode=%s direction=%s", path.name if path else "preview", len(self.cues), self.config.SUBTITLE_MODE, self.config.SUBTITLE_DIRECTION)

    @property
    def enabled(self) -> bool:
        return bool(self.cues)

    def _load_font(self):
        size = max(16, round(min(512., self.eye_height * float(self.config.SUBTITLE_FONT_SCALE))))
        candidates = []
        if self.config.SUBTITLE_FONT:
            candidates.append(self.config.SUBTITLE_FONT)
        candidates.extend(
            [
                r"C:\Windows\Fonts\msyh.ttc",
                r"C:\Windows\Fonts\meiryo.ttc",
                r"C:\Windows\Fonts\arial.ttf",
            ]
        )
        for candidate in candidates:
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
        return ImageFont.load_default()

    def _font_for_line(self, line: SubtitleLine, scale: float = 1.):
        size = int(getattr(self._font, "size", 24))
        if line.font_size is not None:
            size = line.font_size
            if line.play_res_y > 0:
                size = round(self.eye_height * min(1., size / line.play_res_y))
            size = min(max(1, size), 512, max(16, self.eye_height // 4))
        size = max(1, round(size * scale))
        cached = self._font_cache.get(size)
        if cached is not None:
            return cached
        candidates = []
        if self.config.SUBTITLE_FONT:
            candidates.append(self.config.SUBTITLE_FONT)
        candidates.extend(
            [
                r"C:\Windows\Fonts\msyh.ttc",
                r"C:\Windows\Fonts\meiryo.ttc",
                r"C:\Windows\Fonts\arial.ttf",
            ]
        )
        for candidate in candidates:
            try:
                font = ImageFont.truetype(candidate, size=size)
                self._font_cache[size] = font
                return font
            except OSError:
                continue
        self._font_cache[size] = ImageFont.load_default(size=size)
        return self._font_cache[size]

    def cue_at(self, seconds: float) -> SubtitleCue | None:
        if not self.cues:
            return None
        stop = bisect.bisect_right(self.starts, seconds)
        first = bisect.bisect_right(self._max_ends, seconds, 0, stop)
        if first == stop:
            return None
        if stop == first + 1:
            return self.cues[first]
        active = [cue for cue in self.cues[first:stop] if seconds < cue.end]
        lines = tuple(line for cue in active for line in (cue.lines or (SubtitleLine(cue.text),)))
        return SubtitleCue(active[-1].start, min(cue.end for cue in active),
                           "\n".join(line.text for line in lines), lines)

    def text_at(self, seconds: float) -> str:
        cue = self.cue_at(seconds)
        return cue.text if cue is not None else ""

    def overlay_for_time(self, seconds: float) -> tuple[np.ndarray, int, int] | None:
        cue = self.cue_at(seconds)
        if cue is None or not cue.text:
            self._prewarm_around(seconds)
            return None
        key = self._overlay_key(cue)
        cached_overlay: tuple[np.ndarray, int, int] | None = None
        with self._lock:
            if key in self._cache:
                cached_overlay = self._cache[key]
                future = None
            else:
                future = self._pending.get(key)
                if future is None:
                    future = _PROJECT_EXECUTOR.submit(self._render_and_store, key)
                    self._pending[key] = future
                if not self.blocking and not future.done():
                    return None
        if future is None:
            self._prewarm_around(seconds)
            return cached_overlay
        try:
            overlay = future.result()
        except Exception as e:
            with self._lock:
                self._pending.pop(key, None)
            log.warning("subtitle render failed: %s", e)
            return None
        self._prewarm_around(seconds)
        return overlay

    def _overlay_key(self, cue: SubtitleCue) -> tuple:
        # Each renderer owns its immutable settings and cache.
        return cue.lines or (SubtitleLine(cue.text),)

    def _prewarm_around(self, seconds: float) -> None:
        idx = max(0, bisect.bisect_left(self.starts, seconds))
        for cue in self.cues[idx : idx + 4]:
            self._submit_render(self._overlay_key(cue))

    def _submit_render(self, key: tuple) -> None:
        with self._lock:
            if key in self._cache or key in self._pending:
                return
            future = _PROJECT_EXECUTOR.submit(self._render_and_store, key)
            self._pending[key] = future

    def _render_and_store(self, key: tuple) -> tuple[np.ndarray, int, int] | None:
        started = time.perf_counter()
        try:
            overlay = self._render_text_overlay(key)
        except (ValueError, OverflowError, OSError, MemoryError) as exc:
            log.warning("Skipping unreadable subtitle cue: %s", exc)
            overlay = None
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        with self._lock:
            if len(self._cache) >= 8:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = overlay
            self._pending.pop(key, None)
        if elapsed_ms >= 100.0:
            log.info("subtitle overlay rendered: text_len=%d elapsed=%.1fms cache=%d pending=%d", sum(len(line.text) for line in key), elapsed_ms, len(self._cache), len(self._pending))
        return overlay

    def _render_text_overlay(self, styled_lines: tuple[SubtitleLine, ...]) -> tuple[np.ndarray, int, int]:
        if len(styled_lines) > 128 or sum(len(line.text) for line in styled_lines) > 4096:
            raise ValueError("subtitle cue too large")
        direction = self.config.SUBTITLE_DIRECTION
        vertical = direction.startswith("vertical")
        inset_x = inset_y = 0
        if self.packed_flat:
            # All six mask blocks lie in corners. Keep horizontal lines in
            # the middle rows, vertical text in the middle columns.
            from pipeline.alpha_packer import PACK_SCALE

            if vertical:
                inset_x = math.ceil(self.eye_width * PACK_SCALE / 2) + 1
            else:
                inset_y = math.ceil(self.eye_height * PACK_SCALE / 2) + 1
        if self.mode == "dual" and not self.project:
            inset_x += (abs(self.parallax_px()) + 1) // 2
        safe_w = max(1, self.eye_width - inset_x * 2)
        safe_h = max(1, self.eye_height - inset_y * 2)
        margin = max(0, round(self.eye_height * min(1., float(self.config.SUBTITLE_MARGIN_V_SCALE))))
        stroke = max(0, round(getattr(self._font, "size", 24) * min(.5, float(self.config.SUBTITLE_OUTLINE_SCALE))))
        if vertical:
            image = self._render_vertical_image(styled_lines, stroke)
            image.thumbnail((safe_w, safe_h), Image.Resampling.LANCZOS)
        else:
            image = self._render_horizontal_image(styled_lines, safe_w, safe_h, stroke)
        left = (self.eye_width - image.width) // 2
        top = (self.eye_height - image.height) // 2
        if vertical and not direction.endswith("middle"):
            edge = min(left, max(inset_x, margin))
            left = edge if direction.endswith("left") else self.eye_width - image.width - edge
        if not vertical and not direction.endswith("middle"):
            edge = min(top, max(inset_y, margin))
            top = edge if direction.endswith("top") else self.eye_height - image.height - edge
        return np.asarray(image, dtype=np.uint8), left, top

    def _render_horizontal_image(self, styled_lines: tuple[SubtitleLine, ...], safe_w: int,
                                 safe_h: int, outline: int) -> Image.Image:
        # As in the player's projected_subtitles.gd, keep a fixed text area.
        # Draw the outline into the surrounding margin. Only refit overflowing
        # cues, using integer glyph sizes before either eye samples the patch.
        draw = ImageDraw.Draw(Image.new("L", (1, 1)))
        base = getattr(self._font, "size", 24)
        largest = max([base] + [self._font_for_line(line).size for line in styled_lines if line.font_size])
        pixels = largest
        while True:
            scale = pixels / largest
            stroke = round(outline * scale)
            wrap = max(1, min(int(self.eye_width * .86), safe_w - 2 * stroke))
            rows = []
            for line in styled_lines:
                font = self._font_for_line(line, scale)
                for text in self._wrap_text(line.text, wrap, font):
                    box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
                    rows.append((line, text, font, box))
            width = max((box[2] - box[0] for _, _, _, box in rows), default=1)
            ink_height = sum(box[3] - box[1] for _, _, _, box in rows)
            gaps = max(0, len(rows) - 1)
            line_gap = max(2, round(base * scale * .18))
            if pixels == 1 and gaps:
                line_gap = min(line_gap, max(0, (safe_h - ink_height) // gaps))
            height = ink_height + gaps * line_gap + 2 * stroke
            if width <= safe_w and height <= safe_h:
                break
            if pixels == 1:
                raise ValueError("subtitle cannot fit at minimum font size")
            ratio = min(safe_w / max(1, width), math.sqrt(safe_h / max(1, height)))
            pixels = max(1, min(pixels - 1, math.floor(pixels * ratio)))
        width = min(safe_w, width + 2 * stroke)
        image = _canvas(width, height)
        draw = ImageDraw.Draw(image)
        alpha = int(round(255 * float(self.config.SUBTITLE_ALPHA)))
        y = stroke
        for line, text, font, box in rows:
            line_w = box[2] - box[0]
            x = max(0, (width - line_w) // 2)
            fill_rgb = line.primary_color or _subtitle_color(self.config)
            outline_rgb = line.outline_color or self.config.SUBTITLE_OUTLINE_COLOR
            draw.text(
                (x - box[0], y - box[1]),
                text,
                font=font,
                fill=(*fill_rgb, alpha),
                stroke_width=stroke,
                stroke_fill=(*outline_rgb, alpha),
            )
            y += box[3] - box[1] + line_gap
        return image

    def _render_vertical_image(self, styled_lines: tuple[SubtitleLine, ...], stroke: int) -> Image.Image:
        columns = [
            (line, [char for char in line.text.replace("\r", "").replace("\n", "") if not char.isspace()])
            for line in styled_lines
            if line.text.strip()
        ]
        if not columns:
            columns = [(SubtitleLine(""), [""])]
        dummy = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        draw = ImageDraw.Draw(dummy)
        font_size = max(1, int(getattr(self._font, "size", 24)))
        col_gap = max(6, int(round(font_size * 0.28)))
        measured: list[tuple[SubtitleLine, list[str], int, int, list[tuple[int, int, int, int]]]] = []
        for source, chars in columns:
            font = self._font_for_line(source)
            boxes = [draw.textbbox((0, 0), char, font=font, stroke_width=stroke) for char in chars]
            size = max(1, int(getattr(font, "size", font_size)))
            col_width = max(size, max((box[2] - box[0] for box in boxes), default=size)) + stroke * 2
            cell_height = max(size, max((box[3] - box[1] for box in boxes), default=size)) + max(0, stroke * 2)
            measured.append((source, chars, col_width, cell_height, boxes))
        width = sum(item[2] for item in measured) + col_gap * max(0, len(measured) - 1)
        height = max(
            (item[3] * len(item[1]) + stroke * 2 for item in measured),
            default=font_size,
        )
        image = _canvas(width, height)
        draw = ImageDraw.Draw(image)
        alpha = int(round(255 * float(self.config.SUBTITLE_ALPHA)))
        x = 0
        for source, chars, col_width, cell_height, boxes in measured:
            fill_rgb = source.primary_color or _subtitle_color(self.config)
            outline_rgb = source.outline_color or self.config.SUBTITLE_OUTLINE_COLOR
            font = self._font_for_line(source)
            col_height = cell_height * len(chars) + stroke * 2
            y = max(stroke, (height - col_height) // 2 + stroke)
            for char, box in zip(chars, boxes):
                char_w = box[2] - box[0]
                char_h = box[3] - box[1]
                cell_x = x + max(0, (col_width - char_w) // 2) - box[0]
                cell_y = y + max(0, (cell_height - char_h) // 2) - box[1]
                draw.text(
                    (cell_x, cell_y),
                    char,
                    font=font,
                    fill=(*fill_rgb, alpha),
                    stroke_width=stroke,
                    stroke_fill=(*outline_rgb, alpha),
                )
                y += cell_height
            x += col_width + col_gap
        return image

    def positioned_overlays(self, overlay):
        """Return clipped, final-raster RGBA tiles, independently sampled per eye."""
        if overlay is None:
            return []
        if overlay is self._last_overlay:
            return self._positions
        try:
            tiles = self._position_tiles(overlay)
        except (ValueError, OverflowError, MemoryError) as exc:
            log.warning("Skipping invalid subtitle projection: %s", exc)
            tiles = []
        self._last_overlay, self._positions = overlay, tiles
        return tiles

    def _position_tiles(self, overlay):
        tiles = []
        width, height = self.eye_width, self.eye_height
        indices = (0, 1) if self.mode == "dual" else (int(self.mode == "right"),)
        for eye in indices:
            tile = overlay
            if self.project:
                tile = project_eye(overlay, (width, height),
                                   eye_x=(eye - .5)*IPD_METERS if self.mode == "dual" else 0.,
                                   distance=self.config.SUBTITLE_DISTANCE_M,
                                   fov=self.config.SUBTITLE_FOV, yaw=self.config.SUBTITLE_YAW,
                                   pitch=self.config.SUBTITLE_PITCH, fisheye_fov=self.fisheye_fov)
                if tile is None:
                    continue
            rgba, x, y = tile
            if self.mode == "dual" and not self.project:
                shift = self.parallax_px()
                x += shift // 2 if eye else -(shift - shift // 2)
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(width, x + rgba.shape[1]), min(height, y + rgba.shape[0])
            if x1 > x0 and y1 > y0:
                pixels = np.ascontiguousarray(rgba[y0-y:y1-y, x0-x:x1-x])
                slot = 1 - eye if self.swap_eyes else eye
                tiles.append((pixels, slot*width + x0, y0))
        return tiles

    def _wrap_text(self, text: str, max_width: int, font) -> list[str]:
        dummy = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        draw = ImageDraw.Draw(dummy)
        out: list[str] = []
        for raw_line in text.splitlines() or [text]:
            chars = list(raw_line.strip())
            line = ""
            for char in chars:
                candidate = line + char
                box = draw.textbbox((0, 0), candidate, font=font)
                if line and box[2] - box[0] > max_width:
                    out.append(line)
                    line = char
                else:
                    line = candidate
            if line:
                out.append(line)
        return out or [text]

    def parallax_px(self) -> int:
        distance_m = max(0.1, float(self.config.SUBTITLE_DISTANCE_M))
        angle_rad = 2 * math.atan(IPD_METERS / (2 * distance_m))
        return -int(round((angle_rad / math.pi) * self.eye_width))
