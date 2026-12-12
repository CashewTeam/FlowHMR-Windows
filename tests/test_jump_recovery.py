import unittest

import numpy as np
import torch

from flowhmr.utils.jump_recovery import JointWindows, apply_lift, jump_lift, landing_offsets


def take(height=.35, present=0., duration=16):
    n = 55
    t = (np.arange(n)-16)/duration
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
    def test_do_not_compute_skeleton_for_non_flights_or_across_cuts(self):
        def unexpected(block):
            self.fail(f'unexpected skeleton computation for {block}')

        for args in (take(height=0.), take(height=.087, duration=16)):
            args['joints'] = JointWindows(len(args['points']), unexpected)
            self.assertFalse(jump_lift(**args).any())
        args = take()
        args['joints'] = JointWindows(len(args['points']), unexpected)
        shots = [dict(start=0, end=24), dict(start=24, end=55)]
        self.assertFalse(jump_lift(**args, shots=shots).any())

    def test_skeleton_blocks_cached_across_takeoff_landing_and_shot_boundaries(self):
        args = take(present=.06)
        expected = jump_lift(**args)
        calls = []
        joints = args['joints']

        def evaluate(block):
            calls.append((block.start, block.stop))
            return joints[block]

        args['joints'] = JointWindows(len(joints), evaluate, block_size=13)
        shots = [dict(start=0, end=10), dict(start=10, end=55)]
        result = jump_lift(**args, shots=shots)
        np.testing.assert_array_equal(result, expected)
        self.assertEqual(calls, [(13, 26), (26, 39)])
        landing_offsets(result, args['points'], args['observed'], args['joints'])
        self.assertEqual(calls, [(13, 26), (26, 39), (0, 13)])
        np.testing.assert_array_equal(args['joints'][31:55], joints[31:55])
        self.assertEqual(calls[-2:], [(39, 52), (52, 55)])

    def test_side_jump_offsets_only_missing_travel_and_preserves_grounded_stances(self):
        args = take()
        lift = jump_lift(**args)
        points, joints = args['points'], args['joints']
        points[:, [5, 9, 13], 0] = .15
        points[:, [6, 10, 14], 0] = -.15
        joints[:, [16, 17, 1, 2, 7, 8]] = points[:, [5, 6, 9, 10, 13, 14]] * [1, -1, -1]
        step = .45*np.clip((np.arange(len(lift))-16)/16., 0, 1)
        points[:, :, 0] += step[:, None]
        travel = landing_offsets(lift, points, args['observed'], joints)
        np.testing.assert_allclose(travel[:, 0], step, atol=1e-5)
        np.testing.assert_allclose(travel[:, 1:], 0., atol=1e-5)
        # A detector gap or a jump that already travels needs no offset.
        missing = args['observed'].copy()
        missing[20] = False
        self.assertFalse(landing_offsets(lift, points, missing, joints).any())
        joints[:, :, 0] += step[:, None]
        self.assertFalse(landing_offsets(lift, points, args['observed'], joints).any())
        # A steady drift is not evidence for changing the landing position.
        joints[:, :, 0] -= step[:, None]
        points[:, :, 0] += (np.arange(len(lift))*.02-step)[:, None]
        self.assertFalse(landing_offsets(lift, points, args['observed'], joints).any())

    def test_low_hops_need_duration_and_torso_agreement(self):
        hop = take(height=.087, duration=8)
        self.assertAlmostEqual(float(jump_lift(**hop).max()), .087, delta=.004)
        partial = take(height=.087, duration=8, present=.03)
        self.assertAlmostEqual(float(jump_lift(**partial).max()), .057, delta=.004)
        self.assertFalse(jump_lift(**take(height=.087, duration=16)).any())
        hop['points'][18:23, [5, 6], 1] += .04
        self.assertFalse(jump_lift(**hop).any())

    def test_static_obstacle_can_briefly_hide_shoes_near_apex(self):
        args = take()
        args['boxes'][20:29, 3] = 356.
        self.assertAlmostEqual(float(jump_lift(**args).max()), .35, delta=.01)
        args['boxes'][24, 3] -= 15.
        self.assertFalse(jump_lift(**args).any())
        args['boxes'][17:32, 3] = 356.
        self.assertFalse(jump_lift(**args).any())

    def test_rise_onto_a_flat_platform_is_not_a_jump(self):
        args = take(0.)
        rise = .22*np.interp(np.arange(55), [14, 18, 30, 34], [0, 1, 1, 0])
        args['points'][:, :, 1] -= rise[:, None]
        args['boxes'][:, [1, 3]] -= 200*rise[:, None]
        self.assertFalse(jump_lift(**args).any())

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
