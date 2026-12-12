from unittest import TestCase

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.alignment import MH
from flowhmr.multishot.camera import Camera, project
from flowhmr.multishot.pivot_camera import _tracked_pivot, _turn, background_shift_path, reframed_path
from flowhmr.multishot.quality import camera_quality, projection_check


class PivotCameraTest(TestCase):
    def test_background_shift_ignores_foreground_and_rejects_parallax(self):
        class Capture:
            def set(self, prop, value):
                self.i = value
                return True

            def read(self):
                self.i += 1
                return True, frames[self.i-1]

        rng = np.random.default_rng(2026)
        bg = cv2.GaussianBlur(rng.integers(0,256,(240,320,3),dtype=np.uint8), (5,5), 0)
        lens = np.tile([[400.,0.,160.],[0.,400.,120.],[0.,0.,1.]], (24,1,1))
        boxes = np.tile([116.,32.,204.,224.], (24,1))
        points = np.full((24,70,3), 4.)

        def solve():
            return background_shift_path(Capture(), 0, boxes, lens, points, lambda: None)

        for mode in ('static','parallax','shift'):
            frames = []
            for i in range(24):
                delta = 0 if mode == 'static' else -i
                frame = np.roll(bg, delta, axis=0)
                if mode == 'parallax':
                    frame[:,:120] = np.roll(bg[:,:120], delta//2, axis=0)
                cv2.rectangle(frame, (120,35+i), (200,220), (15,5,25), -1)
                frames.append(frame)
            if mode != 'shift':
                self.assertIsNone(solve())
                continue
            path, report = solve()
            self.assertEqual(report['heldout_views'], 23)
            np.testing.assert_allclose(path[:,1,3], -np.arange(24)*.01, atol=.001)
            points[10,:,2] = 2.
            self.assertIsNone(solve())

    def test_reframing_requires_evidence_outside_the_original_field(self):
        class Capture:
            def set(self, prop, value):
                self.i = value
                return True

            def read(self):
                self.i += 1
                return True, frames[self.i-1]

        image = np.full((240,320,3), 185, np.uint8)
        cv2.rectangle(image, (110,46), (206,229), (95,81,78), -1)
        cv2.circle(image, (160,100), 26, (220,140,110), -1)
        lens = np.tile([[400.,0.,160.],[0.,400.,120.],[0.,0.,1.]], (24,1,1))
        points = np.full((24,70,3), 4.)
        dy = np.rint(34*np.sin(np.arange(24)*np.pi/23))
        for border in [cv2.BORDER_REPLICATE, cv2.BORDER_REFLECT]:
            frames = [cv2.warpAffine(image, np.float32([[1,0,0],[0,1,-v]]), (320,240), borderMode=border)
                      for v in dy]
            result = reframed_path(Capture(), 0, lens, points, lambda: None)
            if border == cv2.BORDER_REPLICATE:
                self.assertIsNone(result)
            else:
                self.assertIsNotNone(result)
                np.testing.assert_allclose(result[0][:,1,3], -dy*.01, atol=.011)

    def setUp(self):
        rng = np.random.default_rng(510)
        self.features = rng.normal(size=(120, 32)).astype(np.float32)
        self.lens = np.array([[800., 0., 400.], [0., 800., 300.], [0., 0., 1.]])
        self.matcher = cv2.BFMatcher(cv2.NORM_L2)
        self.uv = rng.uniform([95., 65.], [705., 535.], (120, 2))

    def view(self, uv):
        return uv, self.features, self.lens, (600, 800), 1.

    def turn(self, uv):
        return _turn(self.view(self.uv), self.view(uv), self.matcher)

    def test_perspective_turn_recovers_rotation_with_outliers(self):
        rotation = Rotation.from_euler('xy', [2., -4.], degrees=True).as_matrix()
        homography = self.lens @ rotation @ np.linalg.inv(self.lens)
        target = cv2.perspectiveTransform(self.uv[:, None], homography)[:, 0]
        target[::6] += [80., -50.]
        measured, held_out = self.turn(target)
        np.testing.assert_allclose(measured, rotation, atol=1.e-6)
        self.assertGreaterEqual(len(held_out), 40)
        self.assertLess(held_out.max(), 1.e-5)

    def test_rejects_zoom_local_motion_and_insufficient_support(self):
        self.assertIsNone(self.turn((self.uv - [400., 300.])*1.18 + [400., 300.]))
        self.assertIsNone(self.turn(self.uv[::-1].copy()))
        self.uv = self.uv*.09 + [350., 270.]
        self.assertIsNone(self.turn(self.uv + [20., 0.]))
        self.assertIsNone(_turn(self.view(self.uv), None, self.matcher))

    def test_repetitive_background_tracks_rotation_but_rejects_zoom_and_lost_view(self):
        class Capture:
            def set(self, prop, value):
                self.i = value
                return True

            def read(self):
                self.i += 1
                return True, frames[self.i-1]

        image = np.full((600, 800, 3), 45, np.uint8)
        for y in range(60, 590, 75):
            for x in range(60, 790, 85):
                cv2.rectangle(image, (x-5, y-5), (x+5, y+5), (180, 180, 180), -1)
        turns = Rotation.from_euler('y', np.linspace(0., 3., 10), degrees=True).as_matrix()
        lens = np.tile(self.lens, (len(turns), 1, 1))
        boxes = np.tile([300., 90., 500., 540.], (len(turns), 1))

        def solve():
            return _tracked_pivot(Capture(), 0, boxes, lens, lambda: None)

        frames = [cv2.warpPerspective(image, self.lens @ r @ np.linalg.inv(self.lens), (800, 600))
                  for r in turns]
        path, report = solve()
        np.testing.assert_allclose(path[:, :3, :3], turns, atol=.002)
        np.testing.assert_array_equal(path[:, :3, 3], 0.)
        self.assertEqual(report['heldout_views'], len(turns)-1)
        frames[-1] = np.zeros_like(image)
        self.assertIsNone(solve())
        frames = [cv2.warpAffine(image, cv2.getRotationMatrix2D((400, 300), 0., scale), (800, 600))
                  for scale in np.linspace(1., 1.15, len(turns))]
        self.assertIsNone(solve())

    def test_projection_warning_uses_source_time_and_never_bridges_cuts_or_gaps(self):
        n = 30
        camera = Camera(np.tile(np.eye(4), (n, 1, 1)), np.tile(self.lens, (n, 1, 1)),
                        np.ones(n, bool), np.zeros(n, np.int32), [600, 800], track_start=120)
        camera.shot_ids[5:] = 1
        camera.camera_valid[15] = False
        points, joints = np.zeros((n, 70, 3)), np.zeros((n, 52, 3))
        points[:, :, 2] = joints[:, :, 2] = 4.
        points[:, MH, 0] = .6
        eligible = np.ones(n, bool)
        eligible[[10, 20]] = False
        check = projection_check(camera, camera.K, points, joints, eligible)
        self.assertEqual(check['checked_frames'], 27)
        self.assertEqual(check['warning_ranges'], [[141, 150]])
        quality = camera_quality(dict(projection_check=check, shots=[dict(gravity_source='image', shot=0)]))
        self.assertEqual(quality['projection_warning'], [141, 150])
        self.assertFalse(quality['degraded'])
        points[:, MH, 0] = 0.
        check = projection_check(camera, camera.K, points, joints, eligible)
        self.assertFalse(check['warning_ranges'])

    def test_unobserved_points_on_the_camera_plane_do_not_divide_by_zero(self):
        with np.errstate(divide='raise', invalid='raise'):
            uv, depth = project(np.eye(4)[None], self.lens[None], np.array([[[1., 0., 0.], [0., 0., 2.]]]))
        np.testing.assert_array_equal(depth, [[0., 2.]])
        self.assertTrue(np.isnan(uv[0, 0]).all())
        np.testing.assert_array_equal(uv[0, 1], [400., 300.])
