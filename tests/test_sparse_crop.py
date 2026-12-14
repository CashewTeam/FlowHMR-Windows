import unittest

import numpy as np

from flowhmr.multishot.alignment import MH, SM
from flowhmr.multishot.fixed_camera_refinement import body_evidence
from flowhmr.multishot.sparse_crop import sparse_views


class SparseCropTest(unittest.TestCase):
    def setUp(self):
        n = 24
        self.hw = (480, 640)
        self.K = np.tile([[900., 0., 320.], [0., 900., 240.], [0., 0., 1.]], (n, 1, 1))
        self.rt = np.tile(np.eye(4), (n, 1, 1))
        self.rt[:, :3, :3] = np.diag([1., -1., -1.])
        self.rt[:, :3, 3] = [0., 1., 4.]
        self.rt[:, 0, 3] = np.linspace(-.05, .05, n)
        self.joints = np.zeros((n, 52, 3))
        self.joints[:, SM] = [[.28, 1.5, 0], [-.28, 1.5, 0], [.43, 1.10, .1], [-.43, 1.10, .1],
                              [.41, .9, .2], [-.41, .9, .2], [.18, .85, 0], [-.18, .85, 0],
                              [.18, .65, .1], [-.18, .65, .1], [.20, .10, 0], [-.20, .10, 0]]
        self.joints[:, 15] = [0., 1.72, .05]
        self.joints[:, 10:12] = self.joints[:, 7:9] + [0., -.03, .12]
        xyz = self.joints @ self.rt[:, :3, :3].transpose(0, 2, 1) + self.rt[:, None, :3, 3]
        self.points = np.zeros((n, 70, 3))
        self.points[:, MH] = xyz[:, SM]
        for k, joint, half in [(3, 15, .075), (15, 10, .03), (18, 11, .03)]:
            self.points[:, k:k+2] = xyz[:, joint:joint+1]
            self.points[:, k:k+2, 0] += [half, -half]
        self.support = np.ones(n, bool)
        self.anchor = (np.arange(12), self.rt[:12].copy(), dict(training_frames=[0, 12], scale=1.))

    def solve(self, head=False, check=lambda: None):
        points = self.points.copy()
        points[12:, MH[4:] if head else MH[:8], 2] = -1.
        obs, seen, span = body_evidence(points, self.K, self.support, self.hw)
        return sparse_views([self.anchor], self.rt, self.K, self.joints, points, obs, seen,
                            span, self.support, self.hw, check)

    def test_feet_verify_both_sides_and_stop_at_first_disagreement(self):
        raw = self.rt.copy()
        ids, path, report = self.solve()[0]
        np.testing.assert_array_equal(ids, np.arange(12, 24))
        np.testing.assert_allclose(path, raw[12:], atol=1e-8)
        self.assertEqual(report['validation_frames'], 8)
        self.points[21, 18:20, 0] += .4
        np.testing.assert_array_equal(self.solve()[0][0], np.arange(12, 21))
        self.points[15, 15:17, 0] -= .4
        self.assertEqual(self.solve(), [])
        np.testing.assert_array_equal(self.rt, raw)

    def test_no_jump_or_detection_bridge(self):
        self.support[15] = False
        self.assertEqual(self.solve(), [])
        self.support[15] = True
        self.K[16:, 1, 1] *= 1.3
        self.assertEqual(self.solve(), [])
        self.K[16:, 1, 1] /= 1.3
        self.rt[15:, 0, 3] += .5
        self.assertEqual(self.solve(), [])

    def test_held_out_knees_cannot_steer_fit(self):
        self.points[13::2, MH[8:], 0] += .4
        self.assertEqual(self.solve(), [])

    def test_head_offset_is_calibrated_on_anchor_only(self):
        self.points[:, 3:5, 1] -= .04
        ids, path, _ = self.solve(head=True)[0]
        np.testing.assert_array_equal(ids, np.arange(12, 24))
        np.testing.assert_allclose(path, self.rt[12:], atol=1e-8)
        self.points[12:, 3:5, 0] += .3
        self.assertEqual(self.solve(head=True), [])

    def test_shoulders_alone_or_missing_ear_are_insufficient(self):
        self.points[12:, MH[2:4], 2] = -1.
        self.assertEqual(self.solve(head=True), [])
        self.points[12:, MH[2:4], 2] = 3.9
        self.points[12:, 3, 2] = -1.
        self.assertEqual(self.solve(head=True), [])

    def test_cancellation_is_not_a_rejection(self):
        def stop():
            raise InterruptedError()
        with self.assertRaises(InterruptedError):
            self.solve(check=stop)
