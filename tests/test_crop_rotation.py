"""Independent image support for short losses at the edge of a verified crop."""
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.camera import Camera
from flowhmr.multishot.crop_rotation import _edges, _register, continue_crop_rotation


class CropRotationTest(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(5)
        self.matcher = cv2.BFMatcher(cv2.NORM_L2)
        self.K = np.array([[700., 0., 320.], [0., 700., 240.], [0., 0., 1.]])
        xy = rng.uniform([45., 42.], [595., 430.], (180, 2))
        desc = rng.normal(size=(180, 64)).astype('f4')
        self.source = (xy, desc, self.K, (480, 640), 1.)
        self.r = Rotation.from_euler('xy', [1., -1.3], degrees=True).as_matrix()
        uv = np.column_stack((xy, np.ones(len(xy)))) @ (self.K @ self.r @ np.linalg.inv(self.K)).T
        self.target = (uv[:, :2]/uv[:, 2:], *self.source[1:])
        self.rt = np.tile(np.eye(4), (12, 1, 1))
        self.rt[:, :3, 3] = [0., 1., 2.]
        self.cam = Camera(self.rt, np.tile(self.K, (12, 1, 1)), np.arange(12) < 8,
                          np.zeros(12, int), np.array([480, 640]), 45)
        self.report = dict(shots=[dict(source_frames=[0, 8], scale=1., labels=['cropped_body_validated'])])

    def test_recovers_rotation_despite_outliers_and_checks_raw_angle(self):
        self.target[0][:24] += 100.
        r, count, error = _register(self.source, self.target, self.r, self.matcher)
        np.testing.assert_allclose(r, self.r, atol=1.e-8)
        self.assertGreaterEqual(count, 64)
        self.assertLess(error, 1.e-6)
        self.assertIsNone(_register(self.source, self.target, np.eye(3), self.matcher))

    def test_holdout_corruption_and_watermark_strip_are_rejected(self):
        self.target[0][1::2] += 100.
        self.assertIsNone(_register(self.source, self.target, self.r, self.matcher))
        self.source[0][:, 1] *= .1
        self.assertIsNone(_register(self.source, self.source, np.eye(3), self.matcher))

    def test_does_not_cross_cut_detector_or_join_verified_sections(self):
        allowed = ~self.cam.camera_valid
        allowed[9] = False
        self.assertEqual(list(_edges(self.cam, self.report, allowed)), [(7, 8, 1.)])
        self.cam.shot_ids[8:] = 1
        self.assertEqual(list(_edges(self.cam, self.report, allowed)), [])
        self.cam.shot_ids[:] = 0
        self.cam.camera_valid[9] = True
        self.assertEqual(list(_edges(self.cam, self.report, allowed)), [])

    def test_no_chaining_after_failure_and_absolute_source_times(self):
        raw = self.rt.copy()
        raw[8:, :3] = self.r @ raw[8:, :3]
        boxes = np.tile([100., 100., 250., 370.], (12, 1))
        valid = np.ones(12, bool)
        with patch('cv2.VideoCapture') as cap, patch('flowhmr.multishot.crop_rotation._features',
                                                    side_effect=[self.source, self.target, None]) as features:
            cap.return_value.read.return_value = True, np.zeros((480, 640, 3), np.uint8)
            result, records = continue_crop_rotation('test.mp4', self.cam, raw, boxes, valid,
                                                    self.cam.camera_valid, valid, self.report, lambda: None)
            cap.return_value.release.assert_called_once()
            self.assertEqual(features.call_count, 3)
        self.assertEqual(records[0]['source_frames'], [53, 54])
        self.assertEqual(records[0]['reference_source_frames'], [52])
        self.assertEqual(result.camera_valid.sum(), 9)
        self.assertEqual(self.cam.camera_valid.sum(), 8)
        np.testing.assert_allclose(result.centers[8], self.cam.centers[7], atol=1.e-8)
        np.testing.assert_array_equal(result.RT[:8], self.cam.RT[:8])

    def test_large_baseline_does_not_assume_pure_rotation(self):
        raw = self.rt.copy()
        raw[8:, 0, 3] += .4
        valid = np.ones(12, bool)
        with patch('cv2.VideoCapture') as cap:
            result, records = continue_crop_rotation('test.mp4', self.cam, raw, np.ones((12, 4)), valid,
                                                    self.cam.camera_valid, valid, self.report, lambda: None)
            cap.return_value.read.assert_not_called()
        self.assertEqual(records, [])
        np.testing.assert_array_equal(result.camera_valid, self.cam.camera_valid)
