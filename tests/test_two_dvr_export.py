"""CPU-only checks for offline 2D-to-3D export and reuse."""
import argparse
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from offline import two_dvr
from utils.two_dvr_manifest import manifest_path, two_dvr_output_matches


def _args(*options):
    parser = argparse.ArgumentParser()
    two_dvr._add_common_args(parser)
    args = parser.parse_args(["--model", "zipdepth", "--hole-fill", "stretch",
                              "--pipeline", "ffmpeg", "--skip-existing", *options])
    args.start = args.duration = 0.0
    args.segment = None
    return args


def test_skip_requires_matching_source_settings_and_output(tmp_path, monkeypatch):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"source")
    args = _args()
    out = two_dvr.output_path(src, None, args.projection, args.model, 0, 0, fill=args.hole_fill)
    out.write_bytes(b"legacy")

    def convert(*_):
        out.write_bytes(b"render")
        return 0

    run = Mock(side_effect=convert)
    monkeypatch.setattr(two_dvr, "_run_clip", run)
    monkeypatch.setattr(two_dvr.config, "TWO_DVR_EYE_DISTANCE_MM", args.eye_distance)
    get_engine = Mock()

    def check(expected_runs):
        assert two_dvr._run_one(get_engine, args, src) == 0
        assert get_engine.call_count == expected_runs
        assert run.call_count == expected_runs

    check(1)
    check(1)
    assert two_dvr_output_matches(src, out, model="zipdepth", hole_fill="stretch", strength=.5)
    assert not two_dvr_output_matches(src, out, model="zipdepth", hole_fill="stretch", strength=2.5)
    args.strength = 2.5
    check(2)
    check(2)
    args.max_side = 1280
    check(3)
    args.bitrate = "35M"
    check(4)
    src.write_bytes(b"new source")
    check(5)
    out.write_bytes(b"truncated")
    check(6)
    manifest_path(out).write_text("{", encoding="utf-8")
    check(7)
    args.skip_existing = False
    check(8)


def test_segments_with_same_filename_match_all_ranges_and_keep_record_on_failure(tmp_path, monkeypatch):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"source")
    args = _args()
    args.segment = [(0, 1), (2, 4)]
    out = two_dvr.output_path(src, None, args.projection, args.model, 0, 0, args.segment, args.hole_fill)

    def convert(engine, args, src, segments, path):
        assert path == out
        path.write_bytes(b"success")
        return 0

    run = Mock(side_effect=convert)
    monkeypatch.setattr(two_dvr, "_run_segments", run)
    get_engine = Mock()
    assert two_dvr._run_one(get_engine, args, src) == 0
    assert two_dvr._run_one(get_engine, args, src) == 0
    get_engine.assert_called_once()
    assert run.call_count == 1
    assert not two_dvr_output_matches(src, out, model="zipdepth", hole_fill="stretch", strength=.5)
    args.segment = [(0, 1.25), (2, 4)]
    assert two_dvr._run_one(get_engine, args, src) == 0
    assert run.call_count == 2
    saved = manifest_path(out).read_bytes()
    args.segment = [(0, 1.25), (2.5, 4)]
    run.side_effect = None
    run.return_value = 1
    assert two_dvr._run_one(get_engine, args, src) == 1
    assert manifest_path(out).read_bytes() == saved


def test_window_is_never_silently_ignored():
    assert _args().temporal_window == _args("--temporal-window", "0").temporal_window == 0
    with pytest.raises(SystemExit) as error:
        _args("--temporal-window", "5")
    assert error.value.code == 2


@pytest.mark.parametrize("flag", ["--no-temporal-norm", "--temporal-depth-mode=flow", "--strength=nan"])
def test_player_rejects_ineffective_or_invalid_controls_before_opening_model(flag, capsys):
    with pytest.raises(SystemExit) as error:
        two_dvr.main(["single", "movie.mp4", flag])
    assert error.value.code == 2
    assert ("must be finite" if "nan" in flag else "scene lock") in capsys.readouterr().err


@pytest.mark.parametrize("options", [
    ["--duration", "-1"], ["--start", "nan"], ["--segment", "0-inf"],
    ["--duration", "1", "--segment", "0-2"],
])
def test_invalid_ranges_rejected_before_model_load(options):
    with pytest.raises(SystemExit) as error:
        two_dvr.main(["single", "movie.mp4", *options])
    assert error.value.code == 2


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
def test_short_audio_preserves_video_tail_and_segment_audio(tmp_path, monkeypatch):
    src = tmp_path / "short_audio.mp4"
    subprocess.run([two_dvr.FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=128x72:rate=30:duration=3", "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=stereo:d=1", "-c:v", "mpeg4", "-c:a", "aac",
                    str(src)], check=True, timeout=20)
    monkeypatch.setattr(two_dvr.config, "PASSTHROUGH_VCODEC", "mpeg4")
    renderer = SimpleNamespace(out_w=256, out_h=72, render=lambda frame, _: np.tile(frame, (1, 2, 1)))
    monkeypatch.setattr(two_dvr, "_make_renderer", lambda *a: renderer)
    engine = SimpleNamespace(providers=["cpu"], predict_batch=lambda *a, **kw: [None])
    args = _args()

    def check(path, frames):
        raw = subprocess.check_output([two_dvr.FFPROBE, "-v", "error", "-show_entries",
                                       "stream=codec_type,duration,nb_frames", "-of", "json", str(path)])
        streams = {s["codec_type"]: s for s in json.loads(raw)["streams"]}
        assert int(streams["video"]["nb_frames"]) == frames
        assert float(streams["audio"]["duration"]) == pytest.approx(frames / 30, abs=.03)

    full = tmp_path / "full.mp4"
    assert two_dvr.convert_clip(src, full, engine, args, 0, 0) == 0
    check(full, 90)
    joined = tmp_path / "joined.mp4"
    # The second cut begins after audio EOF and runs beyond video EOF.
    assert two_dvr._run_segments(engine, args, src, [(0, .5), (2.5, 4)], joined) == 0
    check(joined, 30)
    saved = joined.read_bytes()

    def fail_mux(source, video, pending, parts):
        pending.write_bytes(b"incomplete")
        raise OSError("mux failed")

    monkeypatch.setattr(two_dvr, "mux_segment_audio", fail_mux)
    with pytest.raises(OSError, match="mux failed"):
        two_dvr._run_segments(engine, args, src, [(0, .1)], joined)
    assert joined.read_bytes() == saved
    assert not list(tmp_path.glob("*.partial.*"))


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
def test_raw_hevc_mux_rounds_absolute_frame_boundaries(tmp_path, monkeypatch):
    from offline.two_dvr_pynv import _open_muxer
    encoders = subprocess.check_output([two_dvr.FFMPEG, "-hide_banner", "-encoders"])
    if b"libx265" not in encoders:
        pytest.skip("requires libx265")
    monkeypatch.setattr(two_dvr.config, "PASSTHROUGH_HEVC_BF", "0")
    raw = subprocess.check_output([
        two_dvr.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=60:d=2",
        "-c:v", "libx265", "-x265-params", "bframes=0:log-level=error:pools=1", "-f", "hevc", "-",
    ], timeout=30)
    for rate in (60000 / 1001, 900000 / 15023):
        out = tmp_path / f"{rate}.mp4"
        proc = _open_muxer(out, rate, out, 0, 120 / rate, False)
        _, err = proc.communicate(raw, timeout=30)
        assert proc.returncode == 0, err
        data = json.loads(subprocess.check_output([
            two_dvr.FFPROBE, "-v", "error", "-show_entries", "stream=time_base:packet=pts,dts,duration",
            "-of", "json", str(out),
        ]))
        assert data["streams"][0]["time_base"] == "1/90000"
        assert len(data["packets"]) == 120
        for i, packet in enumerate(data["packets"]):
            assert packet["pts"] == packet["dts"]
            assert abs(packet["pts"] - i * 90000 / rate) <= .500001
            assert abs(packet["pts"] + packet["duration"] - (i+1) * 90000 / rate) <= .500001
