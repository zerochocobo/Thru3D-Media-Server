from __future__ import annotations

import asyncio
import threading
from functools import partial
from types import SimpleNamespace

import pytest

from http_app import routes_media as routes
from http_app.vmp4_frames import Vmp4FramesFiller
from pipeline import pynv_stream
from pipeline.passthrough_vmp4_frames import iter_vmp4_frames_range
from pipeline.passthrough_vmp4_slot import hevc_annexb_to_length_prefixed_sample
from tests.test_passthrough_vmp4_frames import _build


def test_window_limits_frame_count_and_bytes_even_for_empty_tail_samples():
    run = Vmp4FramesFiller("test", "green", max_bytes=7, max_frames=3)
    reader = object()
    for i, data in enumerate((b"abcd", b"efg", b"h", b"", b"", b"")):
        run.read(reader, i, 0)
        assert run.publish(data)
        assert run.peek(i) == data
        assert run.buffered_bytes <= 7
        assert len(run.available()) <= 3
        if i == 2:
            assert run.available() == range(1, 3)
            assert run.buffered_bytes == 4
    assert run.buffered_bytes == 0
    assert run.available() == range(3, 6)
    with pytest.raises(ValueError, match="exceeds frame buffer"):
        run.publish(b"12345678")


def test_slow_range_reader_protects_its_sample_until_it_moves():
    run = Vmp4FramesFiller("test", "green", max_bytes=4)
    slow, fast = object(), object()
    assert run.publish(b"aaaa")
    assert run.read(slow, 0, 0) == b"aaaa"
    assert run.read(fast, 1, 0) is None
    done = threading.Event()

    def produce():
        if run.publish(b"bbbb"):
            done.set()

    worker = threading.Thread(target=produce, daemon=True)
    worker.start()
    try:
        assert not done.wait(0.05)
        assert run.peek(0) == b"aaaa"
        run.release_reader(slow)
        assert done.wait(2)
        assert run.read(fast, 1, 0) == b"bbbb"
        assert run.peek(0) is None
    finally:
        run.stop()
        worker.join(2)


def _au(i):
    return b"\x00\x00\x00\x01" + bytes([38 if i % 5 == 0 else 2, 1, i + 1]) + b"HEVC"


@pytest.fixture
def playback(monkeypatch, tmp_path):
    layout = _build(tmp_path, fps=10, gop=5, duration=5)
    root = tmp_path / "cache"
    starts = []
    releases = []
    windows = {}

    def frames(source, *, start_sec, frame_count, **kwargs):
        start = round(start_sec * layout.fps)
        starts.append(start)
        for i in range(start, start + frame_count):
            yield _au(i)

    monkeypatch.setattr(routes, "_vmp4_frames_fillers", windows)
    monkeypatch.setattr(routes, "RUNTIME_CACHE_DIR", root)
    monkeypatch.setattr(routes, "_vmp4_slot_output_template", lambda *_: SimpleNamespace(width=64, height=64))
    monkeypatch.setattr(routes, "_vmp4_frames_cached_layout", lambda *_: layout)
    monkeypatch.setattr(routes, "PASSTHROUGH_SEEK_VMP4_SLOT_BUILD_PLACEHOLDER", True)
    monkeypatch.setattr(routes, "PASSTHROUGH_SEEK_VMP4_FRAMES_PROBE_BYTES", 0)
    monkeypatch.setattr(routes, "PASSTHROUGH_SEEK_VMP4_FRAMES_MAX_ACTIVE", 1)
    monkeypatch.setattr(routes, "acquire_matter", lambda **kw: object())
    monkeypatch.setattr(routes, "release_matter", releases.append)
    monkeypatch.setattr(pynv_stream, "iter_pynv_passthrough_annexb_frames", frames)
    # Smaller than even one GOP. A reader must advance before encoding can continue.
    monkeypatch.setattr(routes, "_Vmp4FramesFiller", partial(Vmp4FramesFiller, max_frames=3))

    def request(header=None, head=False, mode="green"):
        return routes._seek_vmp4_frames_response(
            path=layout.source_path, info=None, output_mode=mode, range_header=header,
            headers={}, head_only=head,
        )

    try:
        yield SimpleNamespace(layout=layout, starts=starts, releases=releases, request=request, windows=windows)
    finally:
        for run in list(windows.values()):
            run.stop()
            assert run.done_event.wait(3)
        assert not root.exists()


def _body(response):
    async def consume():
        return b"".join([part async for part in response.body_iterator])

    return asyncio.run(consume())


def _expected(layout):
    return b"".join(iter_vmp4_frames_range(
        layout, 0, layout.total_size - 1, chunk_size=11,
        wait_for_frame=lambda i: hevc_annexb_to_length_prefixed_sample(_au(i)),
    ))


@pytest.mark.parametrize("header", [None, "bytes=0-"])
def test_http_playback_wraps_window_and_rebuilds_a_backward_seek(playback, header):
    layout = playback.layout
    expected = _expected(layout)
    assert playback.request(head=True).status_code == 200
    assert _body(playback.request("bytes=0-7")) == layout.init[:8]
    assert not playback.starts
    response = playback.request(header)
    assert response.status_code == (206 if header else 200)
    assert response.headers["X-Passthrough-VMP4-Frames-Storage"] == "memory"
    assert _body(response) == expected
    assert playback.starts == [0]
    run = next(iter(playback.windows.values()))
    assert run.done_event.wait(3)
    assert run.available() == range(47, 50)
    # The last frame is still resident. No new encoder should be started.
    start = layout.frames[49].offset + 3
    assert _body(playback.request(f"bytes={start}-")) == expected[start:]
    assert playback.starts == [0]
    # The earlier frame was evicted. Regenerate from the preceding IDR.
    start, end = layout.frames[18].offset + 2, layout.frames[26].offset + 8
    response = playback.request(f"bytes={start}-{end}")
    assert response.status_code == 206
    assert response.headers["Content-Range"] == f"bytes {start}-{end}/{layout.total_size}"
    assert int(response.headers["Content-Length"]) == end - start + 1
    assert _body(response) == expected[start:end + 1]
    assert playback.starts == [0, 15]
    assert run.buffered_bytes == 0


def test_abandoned_response_stops_before_eof_and_releases_matter(playback, monkeypatch):
    monkeypatch.setattr(routes, "_Vmp4FramesFiller", partial(Vmp4FramesFiller, idle_seconds=0.3))
    response = playback.request("bytes=0-")
    assert response.status_code == 206
    run = next(iter(playback.windows.values()))
    assert run.done_event.wait(3)
    assert run.state == "stopped"
    assert run.cursor == run.ahead_frames + 1 < playback.layout.frame_count
    assert len(playback.releases) == 1
    # A paused client can still resume the same response after the idle timeout.
    monkeypatch.setattr(routes, "_Vmp4FramesFiller", Vmp4FramesFiller)
    assert _body(response) == _expected(playback.layout)
    assert playback.starts == [0, 0]


def test_last_small_range_after_sequential_read_waits_for_real_frames(playback, monkeypatch):
    layout = playback.layout
    split = layout.frames[40].offset
    expected = _expected(layout)
    assert _body(playback.request(f"bytes=0-{split - 1}")) == expected[:split]
    monkeypatch.setattr(routes, "PASSTHROUGH_SEEK_VMP4_FRAMES_PROBE_BYTES", layout.total_size - split)
    response = playback.request(f"bytes={split}-")
    assert "X-Passthrough-VMP4-Frames-Probe" not in response.headers
    assert _body(response) == expected[split:]
    assert playback.starts == [0]


def test_switching_titles_releases_old_buffer_and_unblocks_encoder(playback):
    assert playback.request("bytes=0-").status_code == 206
    old = next(iter(playback.windows.values()))
    response = playback.request("bytes=0-", mode="alpha")
    assert old.done_event.wait(3)
    assert old.buffered_bytes == 0
    assert len(playback.windows) == 1
    assert _body(response) == _expected(playback.layout)
