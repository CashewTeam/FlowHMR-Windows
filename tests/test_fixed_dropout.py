import unittest
from unittest.mock import patch

import cv2
import numpy as np

from flowhmr.multishot.background_camera import fixed_dropout_continuity
from flowhmr.multishot.recovery import recover_camera
from test_joined_camera import fixed_tracks


def long_take(shift):
    args = fixed_tracks(600, 138)
    n = len(args['rt'])
    args.update(joined=False, shot_images=np.ones(n, bool), image_continuity=np.ones(n, bool))
    args['observation_support'][600:608] = True
    args['points'][600:608] = args['points'][599]
    args['joints'][:, :, 0] += (.15 * np.sin(np.arange(n)/16))[:, None]
    args['joints'][612:, :, 0] += shift
    return args


class FixedCameraDropoutTest(unittest.TestCase):
    def test_one_static_pose_recovers_shorter_run_without_rewriting_motion(self):
        args = long_take(.19)
        original = args['joints'].copy()
        camera, report = recover_camera(**args)
        self.assertTrue(camera.camera_valid.all())
        np.testing.assert_array_equal(camera.RT, np.broadcast_to(camera.RT[0], camera.RT.shape))
        np.testing.assert_array_equal(args['joints'], original)
        row = report['shots'][0]
        self.assertIn('balanced_fixed_fit', row['labels'])
        self.assertLess(row['balanced_fit']['validation_p99_px'], row['balanced_fit']['previous_p99_px'])
        self.assertLessEqual(max(f['median_error_fraction'] for f in row['retained_fragments']), .12)

    def test_conflicting_evidence_or_missing_gravity_keeps_the_original_gap(self):
        for args in (long_take(1.2), dict(long_take(.19), gravity={}), dict(long_take(.19), joined=True)):
            camera, report = recover_camera(**args)
            self.assertNotIn('balanced_fixed_fit', report['shots'][0]['labels'])
            self.assertFalse(camera.camera_valid[-1])

    def test_only_stationary_scenery_can_extend_camera_over_reacquisition(self):
        class Reader:
            def set(self, prop, index):
                self.frame = index
                return True

            def read(self):
                self.frame += 1
                return True, frames[self.frame-1]

            def release(self):
                pass

        n = 32
        lens = np.tile(np.array([[350.,0.,160.],[0.,350.,120.],[0.,0.,1.]]), (n,1,1))
        boxes = np.tile([90.,20.,230.,200.], (n,1))
        valid = np.ones(n, bool)
        support = valid.copy()
        support[10:18] = False
        support[11:13] = True
        scene = cv2.GaussianBlur(np.random.default_rng(123).integers(0,256,(240,320,3),np.uint8), (5,5), 0)
        with patch('cv2.VideoCapture', return_value=Reader()):
            for change in ('none', 'flash', 'shift', 'missing'):
                frames = [scene.copy() for _ in range(n)]
                for i,frame in enumerate(frames):
                    frame[25+i:150+i,100:210] = 180
                if change == 'flash':
                    frames[14][:] = 0
                if change == 'shift':
                    frames[14] = np.roll(scene, 10, axis=1)
                valid[14] = change != 'missing'
                result = fixed_dropout_continuity('clip', 0, boxes, lens, valid, support, lambda: None, None)
                if change == 'none':
                    np.testing.assert_array_equal(np.flatnonzero(result), np.arange(10,18))
                else:
                    self.assertFalse(result is not None and result.any())
