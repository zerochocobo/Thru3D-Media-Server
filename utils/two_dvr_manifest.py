"""Identity of an offline stereo render, shared by export and playback."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

import config
from utils.offline_outputs import discard_pending_output, pending_output_path, publish_pending_output
from utils.vr_naming import two_dvr_stem

# Bump when depth or stereo rendering changes invalidate previous conversions.
_VERSION = 1
MANIFEST_SUFFIX = ".2dvr.json"
_JOB_KEYS = {"command", "video", "directory", "out_dir", "recursive", "skip_existing"}


def manifest_path(output: Path) -> Path:
    return output.with_suffix(output.suffix + MANIFEST_SUFFIX)


def _stamp(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def conversion_spec(source: Path, args) -> dict:
    """Keep render options, including every ordered segment, but no absolute paths."""
    options = {key: value for key, value in vars(args).items() if key not in _JOB_KEYS}
    options["segment"] = [list(segment) for segment in (options.get("segment") or [])]
    return {
        "version": _VERSION,
        "source": [source.name, *_stamp(source)],
        "options": options,
        "encoding": {
            "codec": config.PASSTHROUGH_VCODEC,
            "preset": config.PASSTHROUGH_PYNV_PRESET,
            "rc": config.PASSTHROUGH_PYNV_RC,
            "gop": config.PASSTHROUGH_GOP,
            "bf": config.PASSTHROUGH_HEVC_BF,
            "bitrate_multiplier": (config.TWO_DVR_BITRATE_MULT_3D if args.projection == "flat3d"
                                   else config.TWO_DVR_BITRATE_MULT_VR),
        },
    }


def read_conversion_spec(output: Path) -> dict | None:
    """Ignore incomplete, unrelated or stale sidecars, including a failed publication."""
    try:
        with manifest_path(output).open("rb") as stream:
            data = stream.read(1024 * 1024)
            if stream.read(1):
                return None
        record = json.loads(data)
        if not isinstance(record, dict) or record.get("version") != _VERSION:
            return None
        stamp = _stamp(output)
        if not stamp[0] or record.pop("output", None) != stamp:
            return None
        return record
    except (OSError, ValueError, RecursionError):
        return None


def save_conversion_spec(output: Path, spec: dict) -> None:
    sidecar = manifest_path(output)
    pending = pending_output_path(sidecar)
    try:
        record = dict(spec, output=_stamp(output))
        pending.write_text(json.dumps(record, allow_nan=False), encoding="utf-8")
        if not publish_pending_output(pending, sidecar):
            raise OSError(f"could not publish {sidecar.name}")
    finally:
        discard_pending_output(pending)


def two_dvr_output_matches(source: Path, output: Path, *, model: str, hole_fill: str, strength: float) -> bool:
    """A full-length flat stereo render can stand in for the requested live settings."""
    spec = read_conversion_spec(output)
    if not spec or not isinstance(options := spec.get("options"), dict):
        return False
    try:
        if spec.get("source") != [source.name, *_stamp(source)]:
            return False
    except OSError:
        return False
    return (
        options.get("projection") == "flat3d"
        and options.get("model") == model
        and options.get("hole_fill") == hole_fill
        and options.get("strength") == strength
        and options.get("eye_distance") == config.TWO_DVR_EYE_DISTANCE_MM
        and options.get("start") == 0 and options.get("duration") == 0
        and options.get("segment") == []
    )


def current_two_dvr_target(source: Path) -> Path:
    stem = two_dvr_stem(f"{source.stem}_{config.TWO_DVR_MODEL}_{config.TWO_DVR_HOLE_FILL}")
    return source.with_name(f"{stem}.mp4")


def reusable_two_dvr_output(source: Path, siblings: Iterable[Path] | None = None) -> Path | None:
    """Share one full-file eligibility check across DLNA, live and seek playback."""
    target = current_two_dvr_target(source)
    if siblings is not None and target not in siblings:
        return None
    try:
        if not target.is_file() or source.samefile(target):
            return None
    except OSError:
        return None
    if not two_dvr_output_matches(
        source, target, model=config.TWO_DVR_MODEL,
        hole_fill=config.TWO_DVR_HOLE_FILL, strength=config.TWO_DVR_STRENGTH,
    ):
        return None
    # The offline render has no realtime burned-in subtitles.
    from pipeline.subtitles import find_subtitle_for_video

    return target if find_subtitle_for_video(source) is None else None
