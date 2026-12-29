import unittest

import numpy as np

from pipeline.matting import _MotionGatedAlpha


class MotionAlphaTests(unittest.TestCase):
    def test_reused_buffers_and_independent_eyes(self):
        gate = _MotionGatedAlpha()
        rgb = np.zeros((2, 3, 2, 2), np.float32)
        alpha = np.full((2, 2, 2), 0.5, np.float32)
        self.assertIs(gate.step(rgb, alpha), alpha)
        rgb[1, 2] = 0.8
        alpha[:] = 0.6
        filtered = gate.step(rgb, alpha)
        np.testing.assert_allclose(filtered[0], 0.561, atol=1e-6)
        np.testing.assert_array_equal(filtered[1], alpha[1])

    def test_large_alpha_change_and_batch_switch_discard_history(self):
        gate = _MotionGatedAlpha()
        rgb = np.zeros((2, 3, 2, 2), np.float32)
        alpha = np.ones((2, 2, 2), np.float32)
        gate.step(rgb, alpha)
        np.testing.assert_array_equal(gate.step(rgb, alpha * 0), 0)
        mono = alpha[:1]
        self.assertIs(gate.step(rgb[:1], mono), mono)
