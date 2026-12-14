import unittest
from unittest.mock import patch

import numpy as np

from flowhmr.multishot.camera import Camera, project
from flowhmr.multishot.framing import smooth_translation
from flowhmr.multishot.runtime import refine_camera_projection
from test_joined_camera import fixed_tracks


class WristFramingTest(unittest.TestCase):
    def test_protects_trained_wrists_without_using_held_out_pixels(self):
        n = 40
        rt = np.tile(np.eye(4), (n, 1, 1))
        lens = np.tile([[700., 0., 320.], [0., 700., 240.], [0., 0., 1.]], (n, 1, 1))
        body = np.tile([0., 0., 4.], (n, 12, 1))
        pixels = project(rt, lens, body)[0]
        pixels[:, :4, 0] += 25.
        pixels[:, 6:, 0] += 25.
        train = np.arange(n) % 2 == 0

        def fit(weight):
            return smooth_translation(rt, lens, body, pixels, np.ones((n, 12), bool), train,
                                      smoothness=3., prior=(.02, .02, .02), check=lambda: None,
                                      wrist_weight=weight)

        regular = fit(None)
        protected = fit(4.)
        self.assertLess(protected[:, 0].max(), regular[:, 0].min())
        self.assertGreater(protected[:, 0].min(), 0.)
        pixels[~train] -= 250.
        np.testing.assert_array_equal(fit(4.), protected)
        np.testing.assert_array_equal(fit(None), regular)

    def test_only_existing_arm_pass_gets_extra_camera_candidate(self):
        data = fixed_tracks(16, 16)
        camera = Camera(data['rt'], data['K'], data['valid'], np.zeros(len(data['rt']), int),
                        np.array([480, 640]), 0)
        j = data['joints']
        for actual, framed, expected in [(j, False, False), (j.copy(), False, True), (j.copy(), True, False)]:
            with patch('flowhmr.multishot.projection_refinement.refine_projection', return_value=camera), \
                    patch('flowhmr.multishot.framing.refine_framing', return_value=camera) as frame:
                refine_camera_projection(camera, data['K'], data['points'], j, data['observation_support'], {},
                                         check=lambda: None, exported_joints=actual, framed_before_wrists=framed)
            self.assertIs(frame.call_args.kwargs['aligned_arms'], expected)
