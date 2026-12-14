import unittest

import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.alignment import MH, SM
from flowhmr.utils.fixed_drift import fixed_drift_offsets
from test_joined_camera import fixed_tracks


class FixedDriftTest(unittest.TestCase):
    def setUp(self):
        track = fixed_tracks(144, 144)
        self.joints, self.points = track['joints'], track['points']
        self.K, self.observed = track['K'], track['valid']
        self.time = np.linspace(0., 1., len(self.K))
        self.clean = self.joints.copy()
        self.clean[:, :, 0] += (.35*np.cos(5.*self.time))[:, None]
        self.clean[:, :, 1] += (.07*np.sin(25.*self.time))[:, None]
        self.drift = .42*np.sin(2*np.pi*self.time)
        self.setup_view(0.)

    def setup_view(self, yaw):
        rot = Rotation.from_euler('y', yaw, degrees=True).as_matrix()
        self.points[:, MH] = self.clean[:, SM]*[1., -1., -1.] + [0., 1., 3.5]
        self.joints = self.clean @ rot.T + self.drift[:, None, None] * rot[:, 0]

    def solve(self, stationary=lambda *_: True, check=lambda: None):
        return fixed_drift_offsets(self.points, self.K, self.observed, self.joints, (480, 640),
                                   stationary, check=check)

    def test_actual_travel_preserved_in_different_world_coordinates(self):
        for yaw in (0., 72., 180., -44.):
            self.setup_view(yaw)
            original = self.joints.copy()
            offset = self.solve()
            self.assertIsNotNone(offset)
            np.testing.assert_array_equal(offset[0], np.zeros(3))
            np.testing.assert_array_equal(offset[:, 1], 0.)
            np.testing.assert_array_equal(original, self.joints)
            axis = Rotation.from_euler('y', yaw, degrees=True).as_matrix()[:, 0]
            self.assertLess(np.max(abs(offset @ axis + self.drift)), .08)

    def test_no_pan_plain_scene_or_cancellation_can_authorize_motion(self):
        for decision in [False, 'plain', None]:
            self.assertIsNone(self.solve(lambda *_: decision))

        def cancel():
            raise InterruptedError()

        with self.assertRaises(InterruptedError):
            self.solve(check=cancel)

    def test_do_not_overwrite_accurate_walk_or_treat_a_turn_as_root_drift(self):
        self.joints = self.clean.copy()
        self.assertIsNone(self.solve())
        self.joints[:, SM[:8], 0] += self.drift[:, None]
        self.assertIsNone(self.solve())

    def test_no_held_out_improvement_on_alternating_errors(self):
        self.joints[1::2, :, 0] -= 2 * self.drift[1::2, None]
        self.assertIsNone(self.solve())

    def test_missing_detection_and_zoom_are_not_stationary_evidence(self):
        self.observed[100:110] = False
        self.assertIsNone(self.solve())
        self.observed[:] = True
        self.K[:, 0, 0] *= 1 + self.time
        self.assertIsNone(self.solve())

    def test_short_detector_dropout_does_not_make_a_hole_in_the_motion(self):
        self.observed[100:103] = False
        self.points[~self.observed] = np.nan
        shift = self.solve()
        self.assertIsNotNone(shift)
        self.assertTrue(np.isfinite(shift).all())
        self.assertLess(np.max(abs(np.diff(shift[:, 0]))), .012)
