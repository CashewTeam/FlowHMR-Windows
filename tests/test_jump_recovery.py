import unittest

import numpy as np
import torch

from flowhmr.utils.jump_recovery import apply_lift, jump_lift


def take(height=.35, present=0.):
    n = 55
    t = (np.arange(n)-16)/16.
    arc = np.maximum(0., 4*t*(1-t))
    # Fixed camera with a 200 px/m image scale, shoes fully in view.
    points = np.zeros((n, 70, 3))
    points[:, :, 2] = 4.
    points[:, [5, 6], 1] = -.45
    points[:, [9, 10], 1] = .05
    points[:, [13, 14], 1] = .9
    points[:, 15:21, 1] = 1.
    points[:, :, 1] -= height*arc[:, None]
    boxes = np.tile([220., 100., 420., 444.], (n, 1))
    boxes[:, [1, 3]] -= 200.*height*arc[:, None]
    joints = np.zeros((n, 52, 3))
    joints[:, :, 1] += present*arc[:, None]
    K = np.tile([[800., 0., 320.], [0., 800., 240.], [0., 0., 1.]], (n, 1, 1))
    return dict(points=points, boxes=boxes, K=K, observed=np.ones(n, bool), joints=joints,
                image_size_hw=(480, 640), stationary=lambda *_: True)


class JumpRecoveryTest(unittest.TestCase):
    def test_missing_height_restored_only_in_flight(self):
        for present in [0., .2, .35]:
            lift = jump_lift(**take(present=present))
            self.assertAlmostEqual(float(lift.max()), .35-present, delta=.02)
            self.assertFalse(lift[:16].any() or lift[33:].any())

    def test_rejects_unverified_camera_cropped_feet_and_tracking_gaps(self):
        for issue in ['camera', 'crop', 'gap', 'lost', 'approach']:
            args = take()
            if issue == 'camera':
                args['stationary'] = lambda *_: False
            elif issue == 'crop':
                args['boxes'][21:27, 3] -= 100
            elif issue == 'gap':
                args['observed'][24] = False
            elif issue == 'lost':
                args['points'][24] = np.nan
            else:
                args['points'][21:27, :, 2] *= 1.3
            self.assertFalse(jump_lift(**args).any(), issue)

    def test_bending_knees_and_one_foot_kicks_do_not_lift_the_body(self):
        args = take()
        args['points'][:, :13] = take(0.)['points'][:, :13]
        self.assertFalse(jump_lift(**args).any())
        args = take()
        args['points'][:, 18:21] = take(0.)['points'][:, 18:21]
        self.assertFalse(jump_lift(**args).any())

    def test_bridges_two_missed_boxes_only_with_continuous_measured_joints(self):
        args = take()
        args['observed'][19:21] = False
        self.assertAlmostEqual(float(jump_lift(**args).max()), .35, delta=.02)
        args['observed'][21] = False
        self.assertFalse(jump_lift(**args).any())
        args['observed'][21] = True
        args['points'][20, 10, 0] += .2
        self.assertFalse(jump_lift(**args).any())

    def test_translation_and_contact_changes_do_not_modify_input(self):
        lift = jump_lift(**take())
        src = dict(trans=torch.ones((1, 55, 3)), foot_contacts=torch.ones((1, 55, 4)),
                   rot6d=torch.ones((1, 55, 52, 6)), pelvis_world=torch.zeros((1, 55, 3)))
        out = apply_lift(src, lift)
        self.assertTrue(src['trans'].eq(1).all() and src['foot_contacts'].eq(1).all())
        self.assertTrue(out['trans'][0, :, [0, 2]].eq(1).all())
        np.testing.assert_allclose(out['trans'][0, :, 1], 1+lift)
        self.assertTrue(out['foot_contacts'][0, lift > 0].eq(0).all())
        self.assertTrue(out['foot_contacts'][0, lift == 0].eq(1).all())
        self.assertIs(out['rot6d'], src['rot6d'])
        self.assertNotIn('pelvis_world', out)
