"""Source audio for offline stereo video, including non-contiguous cuts."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from utils.subprocess_hidden import hidden_subprocess_kwargs


def has_audio(path: Path) -> bool:
    cmd = [shutil.which("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "a:0",
           "-show_entries", "stream=index", "-of", "csv=p=0", str(path)]
    # Probe failure must not silently publish a video with its audio missing.
    return bool(subprocess.check_output(cmd, **hidden_subprocess_kwargs()).strip())


def _audio_filter(duration: float) -> str:
    # Never use -shortest: short source audio would truncate the video. Preserve
    # delayed starts and limit padding to the actual rendered frame interval.
    filters = "aresample=async=1:first_pts=0"
    if duration > 0:
        filters += f",apad=whole_dur={duration:.9f},atrim=duration={duration:.9f}"
    # Padding an entirely silent interval after audio EOF can yield no PTS.
    # Count samples so concat and AAC still receive continuous timestamps.
    return filters + ",asetpts=N/SR/TB"


def audio_input_args(src: Path, start: float, duration: float, with_audio: bool) -> list[str]:
    if not with_audio:
        return ["-map", "0:v:0"]
    args = ["-ss", f"{start:.9f}"] if start > 0 else []
    if duration > 0:
        args += ["-t", f"{duration:.9f}"]
    return args + ["-i", str(src), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k",
                   "-af", _audio_filter(duration)]


def mux_segment_audio(src: Path, video: Path, out: Path, parts: list[tuple[float, float, float]]) -> None:
    """Join audio in requested order, matching the actual video frames at each cut."""
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-y", "-i", str(video)]
    filters = []
    for i, (start, requested, rendered) in enumerate(parts, 1):
        cmd += ["-ss", f"{start:.3f}", "-t", f"{requested:.3f}", "-i", str(src)]
        # A seek can yield fewer frames than requested at EOF. Adjust each
        # segment locally so timing errors cannot accumulate across cuts.
        filters.append(f"[{i}:a:0]{_audio_filter(rendered)}[a{i}]")
    inputs = "".join(f"[a{i}]" for i in range(1, len(parts) + 1))
    filters.append(f"{inputs}concat=n={len(parts)}:v=0:a=1[audio]")
    cmd += ["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[audio]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(out)]
    subprocess.run(cmd, check=True, **hidden_subprocess_kwargs())
