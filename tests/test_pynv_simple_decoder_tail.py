from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pipeline.pynv_io import PyNvSimpleDecoder


class _FakeDecoder:
    def __init__(self, n: int):
        self.n = n
        self.requests: list[int] = []

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, index: int):
        self.requests.append(index)
        return index


def _make(n: int) -> tuple[PyNvSimpleDecoder, _FakeDecoder]:
    dec = PyNvSimpleDecoder.__new__(PyNvSimpleDecoder)
    fake = _FakeDecoder(n)
    dec._decoder = fake
    dec.bit_depth = 8
    dec._last_index = -1
    dec._skipped_forward = False
    return dec, fake


class PyNvSimpleDecoderTailTest(unittest.TestCase):
    def test_capped_stereo_seek_reads_sequentially_across_gops(self):
        from pipeline import pynv_stream
        from utils.video_metadata import VideoTimingMetadata
        from threading import Event

        info = SimpleNamespace(width=1280, height=720, fps=60000/1001)
        meta = SimpleNamespace(codec=SimpleNamespace(bit_depth=10),
                               timing=VideoTimingMetadata(is_cfr=True, source_fps=info.fps))
        cancel = Event()
        matter = Mock()
        matter.pynv_scaled_size.return_value = (1280, 720)
        with (patch.dict("sys.modules", {"PyNvVideoCodec": Mock()}),
              patch.object(pynv_stream.config, "PASSTHROUGH_PYNV_DECODER", "simple"),
              patch.object(pynv_stream, "PyNvSimpleDecoder") as simple,
              patch.object(pynv_stream, "PyNvThreadedSerialDecoder") as serial,
              patch.object(pynv_stream, "make_frame_stage", return_value=None),
              patch.object(pynv_stream, "find_subtitle_for_video", return_value=None)):
            simple.return_value.info = info
            simple.return_value.__len__.return_value = 120
            serial.side_effect = lambda *a, **kw: (cancel.set(), Mock())[1]
            frames = pynv_stream.iter_pynv_passthrough_annexb_frames(
                Path("clip.mp4"), start_sec=1, frame_count=30, matter=matter, metadata=meta,
                output_mode="two_dvr", max_fps=30, cancel=cancel)
            self.assertEqual(list(frames), [])
            self.assertEqual(serial.call_args.kwargs["start_frame"], 60)
            simple.return_value.stop.assert_called_once()

    def _run(self, dec: PyNvSimpleDecoder, indices: list[int]) -> None:
        from unittest.mock import patch

        with patch("pipeline.pynv_io.GpuNv12Frame.from_decoded_frame", side_effect=lambda f, w, h: f), \
                patch.object(PyNvSimpleDecoder, "info", create=True, new=type("I", (), {"width": 1, "height": 1})()):
            for i in indices:
                dec.frame_at(i)

    def test_skipping_run_never_requests_last_frame(self):
        # 59.94 -> 40fps stride: ..., n-3, n-1. PyNv crashes natively on n-1.
        dec, fake = _make(100)
        self._run(dec, [90, 91, 93, 94, 96, 97, 99])
        self.assertNotIn(99, fake.requests)
        self.assertEqual(fake.requests[-1], 98)

    def test_stays_clamped_after_an_earlier_skip(self):
        dec, fake = _make(100)
        self._run(dec, [10, 12, 13, 97, 98, 99])
        self.assertNotIn(99, fake.requests)

    def test_one_by_one_run_still_gets_last_frame(self):
        dec, fake = _make(100)
        self._run(dec, [95, 96, 97, 98, 99])
        self.assertEqual(fake.requests[-1], 99)

    def test_random_access_to_last_frame_is_untouched(self):
        dec, fake = _make(100)
        self._run(dec, [99])
        self.assertEqual(fake.requests, [99])


if __name__ == "__main__":
    unittest.main()
