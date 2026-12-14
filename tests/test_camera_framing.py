import unittest

import numpy as np

from flowhmr.multishot.alignment import MH
from flowhmr.multishot.camera import Camera
from flowhmr.multishot.framing import _improves, refine_framing
from flowhmr.multishot.partial_camera import recover_cropped_run
from flowhmr.multishot.quality import projection_check
from flowhmr.multishot.runtime import refine_camera_projection
from test_joined_camera import fixed_tracks


class FramingTest(unittest.TestCase):
    def setUp(self):
        data = fixed_tracks(45, 45)
        self.joints, self.points = data['joints'], data['points']
        self.points[45:57] = self.points[0]
        rt, K = data['rt'], data['K']
        rt[:, :3, :3] = np.diag([1., -1., -1.])
        rt[:, :3, 3] = [0., 1., 3.5]
        rt[:51, 0, 3] = np.linspace(.23, .43, 51)
        self.camera = Camera(rt, K, data['valid'], np.arange(len(rt)) // 51,
                             np.array([480, 640]), 120)
        self.support = data['valid'].copy()

    def refine(self, **metadata):
        args = self.camera, self.camera.K, self.points, self.joints, self.support
        self.report = dict(projection_check=projection_check(*args), **metadata)
        return refine_framing(*args, self.report, check=lambda: None)

    def test_drift_improves_on_unused_frames_without_changing_the_next_shot(self):
        joints, rt = self.joints.copy(), self.camera.RT.copy()
        corrected = self.refine()
        self.assertEqual(self.report['projection_check']['warning_ranges'], [])
        self.assertEqual(self.report['projection_check']['checked_frames'], 102)
        details = self.report['framing']['accepted'][0]
        self.assertEqual(details['source_frames'], [120, 171])
        self.assertEqual(details['validation_frames'], 25)
        self.assertLess(details['holdout_median_after_px'], details['holdout_median_before_px'])
        np.testing.assert_array_equal(corrected.RT[51:], rt[51:])
        np.testing.assert_array_equal(corrected.RT[:, :3, :3], rt[:, :3, :3])
        np.testing.assert_array_equal(corrected.K, self.camera.K)
        np.testing.assert_array_equal(self.camera.RT, rt)
        np.testing.assert_array_equal(self.joints, joints)

    def test_no_warnings_and_stationary_camera_leave_the_actor_free_to_move(self):
        self.camera.RT[:, 0, 3] = 0.
        self.assertIs(self.refine(), self.camera)
        self.points[:23, MH, 0] += .36
        self.points[23:51, MH, 0] -= .36
        self.assertIs(self.refine(), self.camera)
        self.assertEqual(self.report['projection_check']['warning_ranges'], [[120, 171]])

    def test_disagreement_between_fitting_and_validation_frames(self):
        self.camera.RT[1:51:2, 0, 3] = -.4
        self.assertIs(self.refine(), self.camera)
        self.assertNotIn('framing', self.report)

    def test_invalid_frames_and_background_only_frames_stay_unchanged(self):
        self.camera.camera_valid[25] = False
        self.support[:7] = False
        result = self.refine()
        np.testing.assert_array_equal(result.RT[:7], self.camera.RT[:7])
        np.testing.assert_array_equal(result.RT[25], self.camera.RT[25])
        np.testing.assert_array_equal(result.camera_valid, self.camera.camera_valid)
        self.assertFalse(np.array_equal(result.RT[26:51], self.camera.RT[26:51]))

    def test_background_cutaway_preserves_the_baseline_to_both_reference_views(self):
        self.support[51:] = False
        rows = [dict(shot=1, source_frames=[171, 222], source_body_visible=False,
                     reference_source_frames=[141, 145])]
        self.camera.RT[:51, 0, 3] = np.linspace(.28, .32, 51)
        new = self.refine(background_alignment=rows)
        change = new.centers - self.camera.centers
        self.assertGreater(np.linalg.norm(change[21]), .1)
        for index in (25, 51, 101):
            np.testing.assert_allclose(change[index], change[21], atol=1e-8)

    def test_torso_improvement_must_not_hide_displaced_arms_or_wrist_outliers(self):
        before = np.full((50, 12), 100.)
        before[:, 2:6] = 10.
        after = before * .3
        mask = np.ones(50, bool)
        span = np.full(50, 480.)
        self.assertTrue(_improves(before, after, mask, mask, span))
        after[:, 2:6] = 11.
        self.assertFalse(_improves(before, after, mask, mask, span))
        after[:, 2:6] = 9.
        after[:6, 4:6] = 60.
        self.assertFalse(_improves(before, after, mask, mask, span))

    def test_exported_pose_is_measured_even_when_a_pre_ik_reference_exists(self):
        self.camera.RT[:, 0, 3] = .015
        actual = self.joints.copy()
        actual[:, 18:22, 0] -= .015
        for framed in (False, True):
            report = {}
            fitted = refine_camera_projection(self.camera, self.camera.K, self.points, self.joints,
                self.support, report, check=lambda: None, exported_joints=actual, framed_before_wrists=framed)
            measured = projection_check(fitted, self.camera.K, self.points, actual, self.support)
            self.assertEqual(report['projection_check'], measured)
            self.assertNotEqual(measured, projection_check(fitted, self.camera.K, self.points,
                                                          self.joints, self.support))

    def test_leg_extension_requires_independent_foot_evidence(self):
        rt = self.camera.RT[:36].copy()
        rt[:, 0, 3] = np.linspace(-.12, .12, len(rt))
        pts, body = self.points[:36].copy(), self.joints[:36].copy()
        pts[:, :, 0] += rt[:, None, 0, 3] + .025 * np.sin(np.arange(36)[:, None] / 5.)
        pts[:, MH[:6], 1] = -5.
        pts[:8, MH[6:8], 1] = -5.
        body[:, [10, 11]] = body[:, [7, 8]]
        pts[:, [15, 16, 18, 19]] = pts[:, MH[[10, 10, 11, 11]]]

        def solve():
            return recover_cropped_run(rt, self.camera.K[:36], body, pts,
                self.support[:36], self.camera.image_size_hw, [0., 1., 0.], check=lambda: None)

        run, = solve()
        np.testing.assert_array_equal(run[0], np.arange(36))
        self.assertEqual(run[2]['foot_verified_frames'], 8)
        self.support[5] = False
        np.testing.assert_array_equal(solve()[0][0], np.arange(6, 36))
        self.support[5] = True
        pts[:8, [15, 16, 18, 19], 0] += .65
        np.testing.assert_array_equal(solve()[0][0], np.arange(8, 36))

    def test_two_equally_supported_close_ups_do_not_pick_an_arbitrary_seed(self):
        self.support[24:28] = False
        self.assertIsNone(self.solve_cropped_segments(self.points[:48].copy()))

    def solve_cropped_segments(self, pts):
        rt = self.camera.RT[:48].copy()
        rt[:, 0, 3] = np.linspace(-.12, .12, len(rt))
        pts[:, :, 0] += rt[:, None, 0, 3]
        pts[:, MH[:6], 1] = -5.
        return recover_cropped_run(rt, self.camera.K[:48], self.joints[:48], pts, self.support[:48],
                                   self.camera.image_size_hw, [0., 1., 0.], check=lambda: None)

    def test_short_reappearance_needs_held_out_ankles_and_never_fills_a_gap(self):
        self.support[27:35] = False
        main, extra = self.solve_cropped_segments(self.points[:48].copy())
        np.testing.assert_array_equal(main[0], np.arange(27))
        np.testing.assert_array_equal(extra[0], np.arange(35, 48))
        self.assertEqual(extra[2]['validation_frames'], 6)
        self.points[35:48, MH[10:], 0] += .6
        main, = self.solve_cropped_segments(self.points[:48].copy())
        np.testing.assert_array_equal(main[0], np.arange(27))

    def test_cancellation_propagates_during_fit(self):
        def stop():
            raise InterruptedError('cancelled')

        args = self.camera, self.camera.K, self.points, self.joints, self.support
        with self.assertRaises(InterruptedError):
            refine_framing(*args, dict(projection_check=projection_check(*args)), check=stop)
