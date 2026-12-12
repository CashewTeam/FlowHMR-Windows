import unittest

import numpy as np

from flowhmr.multishot.recovery import MH, SM, recover_camera


def fixed_tracks(first, last):
    n = first + 12 + last
    rt = np.repeat(np.eye(4)[None], n, axis=0)
    K = np.repeat(np.array([[[660., 0, 320], [0, 660., 240], [0, 0, 1]]]), n, axis=0)
    joints = np.zeros((n, 52, 3))
    joints[:, SM] = [[.20, 1.5, 0], [-.20, 1.5, 0], [.32, 1.2, 0], [-.32, 1.2, 0],
                     [.38, .92, .12], [-.38, .92, .12], [.11, .91, 0], [-.11, .91, 0],
                     [.12, .49, .04], [-.12, .49, .04], [.14, .1, 0], [-.14, .1, 0]]
    points = np.zeros((n, 70, 3))
    points[:, MH] = joints[:, SM] * [1, -1, -1] + [0, 1., 3.5]
    support = np.ones(n, bool)
    support[first:-last] = False
    points[~support] = np.nan
    return dict(rt=rt, K=K, joints=joints, points=points, valid=np.ones(n, bool),
                shots=[dict(id=0, start=0, end=n)], image_size_hw=(480, 640),
                observation_support=support, gravity={0: dict(mean_world_up=[0, -1, 0])},
                track_start=120, joined=True)


class JoinedCameraTest(unittest.TestCase):
    def test_failed_joint_fit_preserves_verified_fixed_run_and_absolute_time(self):
        args = fixed_tracks(58, 32)
        args['joints'][-32:, :, 0] += 1.45
        original = args['joints'].copy()
        with self.assertRaises(ValueError):
            recover_camera(**{**args, 'joined': False})
        camera, report = recover_camera(**args)
        np.testing.assert_array_equal(args['joints'], original)
        np.testing.assert_array_equal(camera.camera_valid, np.arange(102) < 58)
        self.assertEqual(camera.track_start, 120)
        self.assertLess(np.ptp(camera.centers[:58], axis=0).max(), 1e-6)
        row = next(row for row in report['shots'] if 'partial_body_validated' in row['labels'])
        self.assertEqual(row['source_frames'], [0, 58])
        self.assertGreaterEqual(row['validation_frames'], 20)
        self.assertFalse(report['motion_changed'])

    def test_equal_conflicting_tracks_are_not_arbitrarily_assigned_a_camera(self):
        args = fixed_tracks(50, 50)
        args['joints'][-50:, :, 0] += 1.45
        with self.assertRaises(ValueError):
            recover_camera(**args)

    def test_short_moving_join_preserves_the_verified_trajectory(self):
        args = fixed_tracks(58, 32)
        offset = np.linspace(-.2, .2, len(args['rt']))
        args['rt'][:, 0, 3] = offset
        args['points'][:, :, 0] += offset[:, None]
        args['joints'][-32:, :, 0] += 1.45
        camera, _ = recover_camera(**args)
        np.testing.assert_array_equal(camera.camera_valid, np.arange(102) < 58)
        np.testing.assert_allclose(np.diff(camera.centers[:58, 0]), -np.diff(offset[:58]), atol=1e-6)

    def test_compatible_fragments_keep_both_sides_and_leave_the_gap_unobserved(self):
        args = fixed_tracks(60, 34)
        camera, _ = recover_camera(**args)
        np.testing.assert_array_equal(camera.camera_valid, args['observation_support'])
        self.assertLess(np.ptp(camera.centers[camera.camera_valid], axis=0).max(), 1e-6)
