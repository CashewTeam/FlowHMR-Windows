from unittest import TestCase

import numpy as np
import torch

from flowhmr.utils.support_motion import place_support, support_offsets
from flowhmr.utils.jump_recovery import jump_lift
from test_jump_recovery import take


class MovingSupportTest(TestCase):
    def test_step_both_directions_and_no_contact_loss(self):
        for h in [.22, -.16]:
            args = take(0.)
            levels = np.clip((np.arange(55)-19)/6, 0., 1.)*h
            args['points'][:,:,1] -= levels[:,None]
            args['boxes'][:,3] -= levels*200
            self.assertFalse(jump_lift(**args).any())
            delta = support_offsets(**args, lift=np.zeros(55))
            np.testing.assert_allclose(delta[:,1], levels, atol=1.e-6)
            original = dict(trans=torch.zeros((1,55,3)), foot_contacts=torch.ones((1,55,4)))
            result = place_support(original, delta)
            self.assertIs(original['foot_contacts'], result['foot_contacts'])
            self.assertFalse(original['trans'].any())
            np.testing.assert_allclose(result['trans'][0,:,1], levels, atol=1.e-6)

    def test_step_requires_stationary_background_stable_torso_and_valid_track(self):
        for reject in ('camera', 'gap', 'hips', 'covered', 'existing', 'cut'):
            args = take(0.)
            levels = .22*np.clip((np.arange(55)-19)/(1 if reject == 'cut' else 6), 0., 1.)
            args['points'][:,:,1] -= levels[:,None]
            args['boxes'][:,3] -= levels*200
            if reject == 'camera':
                args['stationary'] = lambda *_: 'plain'
            if reject == 'gap':
                args['observed'][20] = False
            if reject == 'hips':
                args['points'][:,9,1] += levels
            if reject == 'covered':
                args['boxes'][28:33,3] -= 40
            if reject == 'existing':
                args['joints'][:,:,1] += levels[:,None]
            self.assertIsNone(support_offsets(**args, lift=np.zeros(55)), reject)

    def test_rigid_translation_requires_matching_ankles_and_stationary_scene(self):
        args = take()
        points, joints = args['points'], args['joints']
        points[:,[5,9,13],0] = .15
        points[:,[6,10,14],0] = -.15
        joints[:, [16,17,1,2,7,8]] = points[0, [5,6,9,10,13,14]] * [1,-1,-1]
        shift = np.linspace(-.4,.4,55)
        points[:,:,0] += shift[:,None]
        lift = jump_lift(**args)
        path = support_offsets(**args, lift=lift)
        np.testing.assert_allclose(path[:,0], shift-shift[0], atol=1.e-5)
        self.assertIsNone(support_offsets(**args, lift=np.zeros(55)))
        points[18:25,13,0] += .14
        self.assertIsNone(support_offsets(**args, lift=lift))
        points[18:25,13,0] -= .14
        args['stationary'] = lambda *_: False
        self.assertIsNone(support_offsets(**args, lift=lift))

    def test_plain_scene_and_long_obstruction_require_loading_and_landing(self):
        for plain in [True, False]:
            args = take()
            if plain:
                args['stationary'] = lambda *_: 'plain'
            else:
                args['boxes'][18:31,3] = 320.
            self.assertFalse(jump_lift(**args).any())
            for sl in (slice(11,14), slice(35,38)):
                args['points'][sl,9:11,1] += .07
            evidence = {}
            self.assertAlmostEqual(float(jump_lift(**args, evidence=evidence).max()), .35, delta=.01)
            self.assertEqual('assumed_static_ranges' in evidence, plain)
            args['points'][35:38,9:11,1] -= .07
            self.assertFalse(jump_lift(**args).any())
