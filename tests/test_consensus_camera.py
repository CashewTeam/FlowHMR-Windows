import unittest

import numpy as np

from flowhmr.multishot.alignment import MH, SM
from flowhmr.multishot.consensus_camera import _depth_prior, recover_consensus, recover_framing, missing_runs


class ConsensusCameraTest(unittest.TestCase):
    def setUp(self):
        n = 64
        self.K = np.tile(np.array([[560.,0.,400.], [0.,560.,300.], [0.,0.,1.]]), (n,1,1))
        self.rt = np.tile(np.eye(4), (n,1,1))
        self.rt[:,1,1] = self.rt[:,2,2] = -1.
        self.rt[:,:3,3] = [0., 1., 4.]
        self.j = np.zeros((n,52,3))
        self.j[:, SM] = [[-.2,1.6,0], [.2,1.6,0], [-.4,1.4,.1], [.4,1.4,.1],
                         [-.5,1.2,.2], [.5,1.2,.2], [-.1,1.,0], [.1,1.,0],
                         [-.1,.5,.1], [.1,.5,.1], [-.1,0,0], [.1,0,0]]
        self.j[:,:,0] += np.linspace(-.15,.15,n)[:,None]
        self.p = np.zeros((n,70,3))
        self.p[:,MH] = self.j[:,SM] @ self.rt[0,:3,:3].T + self.rt[0,:3,3]
        self.ok = np.ones(n, bool)
        self.hw = (600,800)
        self.covered = np.arange(n) < 24

    def solve(self, check=lambda: None):
        return recover_consensus(self.rt, self.K, self.j, self.p, self.ok, self.hw, check)

    def framing(self, displacement):
        return recover_framing(self.K, self.j, self.p, self.ok, self.hw, self.rt,
                               self.covered, displacement, lambda: None)

    def test_detector_loss_does_not_split_the_camera_or_create_observations(self):
        self.ok[13:19] = False
        self.p[~self.ok] = np.nan
        mask, path, proof = self.solve()
        np.testing.assert_array_equal(mask, self.ok)
        np.testing.assert_allclose(path, self.rt, atol=1e-6)
        self.assertEqual(proof['validation_frames'], self.ok.sum()//2)

    def test_two_equally_good_incompatible_origins_do_not_get_spliced(self):
        self.p[:32, MH, 0] -= .65
        self.p[32:, MH, 0] += .65
        self.assertIsNone(self.solve())

    def test_a_contradiction_is_not_an_unobserved_gap(self):
        self.p[13:19, MH, 0] += 1.2
        mask, _, _ = self.solve()
        self.assertFalse(mask[:19].any())
        self.assertTrue(mask[19:].all())

    def test_wrong_validation_frames_and_insufficient_evidence_fail_closed(self):
        self.p[1::2, MH, 0] += 1.
        self.assertIsNone(self.solve())
        self.ok[13:] = False
        self.assertIsNone(self.solve())

    def test_raw_motion_remains_a_single_trajectory(self):
        dx = np.linspace(-.35,.35,len(self.ok))
        self.rt[:,0,3] += dx
        self.p[:,MH,0] += dx[:,None]
        mask, path, proof = self.solve()
        self.assertTrue(mask.all())
        self.assertEqual(proof['method'], 'held_out_raw_similarity')
        np.testing.assert_allclose(path, self.rt, atol=1e-5)

    def test_reuse_does_not_modify_covered_frames_or_extrapolate_forever(self):
        self.ok[36] = False
        before = self.rt.copy()
        runs = list(missing_runs(self.rt, self.K, self.j, self.p, self.ok, self.rt,
                                 self.covered, self.hw, lambda: None))
        ids = np.concatenate([row[0] for row in runs])
        self.assertTrue(np.all(self.ok[ids] & ~self.covered[ids]))
        self.assertLess(ids.max(), 54)
        np.testing.assert_array_equal(self.rt, before)

    def test_panning_requires_independent_evidence_and_preserves_previous_pose(self):
        self.p[24:,MH,0] += np.linspace(0.,.7,40)[:,None]
        self.assertIsNone(self.framing(0.))
        self.p[41] = np.nan
        mask, path, _ = self.framing(25.)
        self.assertFalse(mask[41])
        self.assertFalse(mask[self.covered].any())
        np.testing.assert_array_equal(path[self.covered], self.rt[self.covered])
        self.assertGreater(mask.sum(), 20)
        self.assertLess(np.abs(path[-1,0,3]-.7), .1)
        self.assertLess(np.abs(path[-1,2,3]-4.), .1)

    def test_cancellation_propagates(self):
        def cancel():
            raise InterruptedError()
        with self.assertRaises(InterruptedError):
            self.solve(cancel)

    def test_zoom_uses_calibration_and_held_out_depth(self):
        self.p[24:,MH,2] -= np.minimum(np.arange(40)*.09, 1.8)[:,None]
        mask, path, proof = self.framing(0.)
        self.assertAlmostEqual(proof['calibrated_depth_scale'], 1.)
        self.assertTrue(mask[-1])
        self.assertLess(abs(path[-1,2,3]-2.2), .12)
        np.testing.assert_array_equal(path[self.covered], self.rt[self.covered])
        # Noisy held-out depth must not be accepted even with unchanged pixels.
        self.p[25::2] *= 1.6
        self.assertIsNone(self.framing(20.))

    def test_depth_requires_stable_anchors_and_sustained_change(self):
        train = np.arange(len(self.ok)) % 2 == 0
        def prior():
            return _depth_prior(self.rt, self.rt, self.covered, train, self.j[:,SM], self.p)
        self.p[25::2,MH,2] = 2.
        self.assertIsNone(prior())
        self.p[30:38,MH,2] = 2.
        self.assertIsNone(prior())
        self.p[30:,MH,2] = 2.
        self.assertIsNotNone(prior())
        self.p[:24:4,MH,2] = 2.
        self.assertIsNone(prior())
