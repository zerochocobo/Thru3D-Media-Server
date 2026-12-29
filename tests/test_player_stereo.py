import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from utils.player_models import VIDEO_MODELS
from offline.player_depth import VideoModel
from offline.player_stereo import _stretch_cpu


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native video pipeline")
def test_parallel_analysis_does_not_commit_failed_inference_or_leak_between_clips():
    from offline.player_depth import PlayerDepth

    w, h = 512, 288
    rng = np.random.default_rng(413)
    frame = rng.integers(16, 235, (h-10, w, 3), dtype=np.uint8)
    raw = rng.random((h, w), dtype=np.float32)
    model = SimpleNamespace(size=(w, h), inverse_depth=lambda rgb: raw)
    a = PlayerDepth(model, .0175, True)
    b = PlayerDepth(model, .0175, True)
    try:
        assert a._analysis is not None
        np.testing.assert_array_equal(a.prepare(frame), b.prepare(frame))

        def fail(rgb):
            raise RuntimeError("inference failure")

        model.inverse_depth = fail
        with pytest.raises(RuntimeError, match="inference failure"):
            a.prepare(255 - frame)
        for step in (1, 3, 2):
            picture = np.roll(frame, step, axis=1)
            model.inverse_depth = lambda rgb: np.roll(raw, step, axis=1)
            np.testing.assert_array_equal(a.prepare(picture, step), b.prepare(picture, step))
    finally:
        a.close()
        b.close()
    with pytest.raises(RuntimeError, match="closed"):
        a.prepare(frame)


@pytest.mark.skipif(os.environ.get("PT_RUN_CUDA_TESTS") != "1", reason="requires CUDA")
@pytest.mark.parametrize("size", [(384, 224), (512, 288)])
def test_cuda_steady_edges_tracks_reference_including_padded_edges(size):
    import cupy as cp
    from offline.player_depth import _steady_edges, _luma
    from offline.player_stereo import PlayerStereo

    w, h = size
    rng = np.random.default_rng(92)
    renderer = PlayerStereo(w, h, SimpleNamespace(size=size), cuda=True)
    try:
        for flat in (False, True):
            rgb = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
            if flat:
                rgb[:, :w//2] = 128
            depth = rng.integers(0, 256, (h, w), dtype=np.uint8)
            result = renderer._steady_gpu(depth, _luma(rgb)).get()
            ref = np.rint(_steady_edges(depth.astype(np.float32)/255, rgb)*255)
            error = np.abs(result-ref)
            assert error.max() <= 1 and error.mean() < .001
        renderer.session.inverse_depth = lambda src: np.ones((h,w), np.float32)
        assert renderer.render(cp.asarray(rgb)).shape == (h, w*2, 3)
    finally:
        renderer.close()


def test_zipdepth_larger_is_nearer_and_da3_is_inverted_once():
    raw = np.array([[[[1., 2., 4.]]]], np.float32)
    session = SimpleNamespace(get_inputs=lambda: [SimpleNamespace(name="src", type="tensor(float)")],
                              get_outputs=lambda: [SimpleNamespace(name="depth")],
                              get_providers=lambda: ["cpu"], run=lambda *args: [raw])
    rgb = np.zeros((3, 1, 3), np.float32)
    for key in VIDEO_MODELS:
        np.testing.assert_array_equal(VideoModel(session, key, (3, 1)).inverse_depth(rgb), raw[0, 0])
    np.testing.assert_array_equal(VideoModel(session, "base", (3, 1)).inverse_depth(rgb), 1 / raw[0, 0])


@pytest.mark.parametrize("mode", ["stretch", "layered"])
def test_bright_near_line_moves_right_in_left_eye_and_left_in_right_eye(mode):
    width, height = 320, 96
    frame = np.zeros((height, width, 3), np.uint8)
    frame[:, width//2] = 255
    near = np.full((32, 64), 255, np.uint8)
    shift = .0175 * 2.5
    if mode == "layered":
        from offline.player_layered import LayeredFill
        renderer = LayeredFill(width, height, (64, 32), shift)
        try:
            pair = renderer.render(frame, near)
        finally:
            renderer.close()
    else:
        pair = _stretch_cpu(frame, near, shift * width / 2)
    left, right = np.split(pair[height//2, :, 0], 2)
    half = round(shift * width / 2 * .65)
    assert abs(int(left.argmax()) - width//2 - half) <= 1
    assert abs(int(right.argmax()) - width//2 + half) <= 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native video pipeline")
def test_flat_frame_holds_stabilized_depth_and_reset_starts_a_new_shot():
    from offline.player_stereo import PlayerStereo

    w, h = 96, 64
    raw = np.tile(np.linspace(.1, 1., w, dtype=np.float32), (h, 1))
    model = SimpleNamespace(size=(w, h), inverse_depth=lambda rgb: raw.copy())
    frame = np.random.default_rng(42).integers(20, 220, (h, w, 3), dtype=np.uint8)
    renderer = PlayerStereo(w, h, model, mode="layered")
    try:
        first = renderer.prepare(frame)
        assert np.ptp(first) > 100
        raw.fill(.5)
        np.testing.assert_array_equal(renderer.prepare(frame, frame_step=3), first)
        renderer.reset()
        assert not np.array_equal(renderer.prepare(frame), first)
    finally:
        renderer.close()
