import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from flowhmr.multishot.alignment import MH
from flowhmr.multishot.background_edges import edge_shift, long_edge
from flowhmr.multishot.camera_extensions import bracketed_runs, extend_travel
from flowhmr.multishot.fixed_camera_refinement import body_evidence
from flowhmr.multishot.gravity import _consensus, _stable_bases
from flowhmr.multishot.runtime import _check_retry_result
import test_consensus_camera as fixtures


class CalibrationTest(unittest.TestCase):
    def test_disagreeing_verticals_need_more_than_a_single_vote(self):
        vectors = np.tile([0., -1., 0.], (17, 1))
        vectors[9:] = [0., -.8, .6]
        self.assertFalse(_consensus(vectors, np.full(17, .03))[2])
        vectors[9:12] = vectors[0]
        self.assertTrue(_consensus(vectors, np.full(17, .03))[2])

    def test_calibration_is_independent_of_batch_and_motion_rng(self):
        import torch
        state = torch.get_rng_state()
        one = _stable_bases(0, 1, 2, 8, 4)
        batch = _stable_bases(0, 2, 2, 8, 4)
        self.assertTrue(torch.equal(state, torch.get_rng_state()))
        self.assertTrue(torch.equal(batch, one.repeat(2, 1, 1)))
        torch.testing.assert_close(one.norm(dim=1), torch.ones(2, 4))


class CameraExtensionsTest(unittest.TestCase):
    def setUp(self):
        self.scene = fixtures.ConsensusCameraTest()
        self.scene.setUp()

    def gaps(self, check=lambda: None):
        s = self.scene
        target, visible, span = body_evidence(s.p, s.K, s.ok, s.hw)
        return list(bracketed_runs(s.rt, s.K, s.j, target, visible, span, s.ok, s.covered, s.hw, check))

    def test_matching_anchors_recover_only_observed_frames(self):
        s = self.scene
        s.covered[37:] = True
        s.ok[33] = False
        before = s.rt.copy()
        (ids, path, proof), = self.gaps()
        np.testing.assert_array_equal(ids, np.r_[24:33,34:37])
        np.testing.assert_allclose(path, s.rt[ids], atol=1e-6)
        np.testing.assert_array_equal(before, s.rt)
        self.assertEqual(proof['validation_frames'], 6)

    def test_one_anchor_large_camera_jump_and_bad_holdout_rejected(self):
        s = self.scene
        self.assertFalse(self.gaps())
        s.covered[37:] = True
        s.rt[37,0,3] = 9.
        self.assertFalse(self.gaps())
        s.rt[37,0,3] = 0.
        s.p[25:37:2,MH,0] += 1.
        self.assertFalse(self.gaps())

    def test_gap_cancel_propagates(self):
        self.scene.covered[37:] = True
        def cancel():
            raise InterruptedError()
        with self.assertRaises(InterruptedError):
            self.gaps(cancel)

    def travel(self, measured):
        s = self.scene
        return extend_travel(s.K, s.K, s.j, s.p, s.ok, s.hw, s.rt, s.covered,
                             lambda: None, measured=measured)

    def test_fast_push_in_agrees_with_unused_frames(self):
        s = self.scene
        s.covered[:] = False
        s.p[:,MH,2] += np.linspace(2.,-1.5,64)[:,None]
        s.ok[20] = False
        mask, path, proof = self.travel(False)
        self.assertFalse(mask[20])
        self.assertGreater(mask.sum(), 45)
        np.testing.assert_allclose(path[mask,2,3], s.p[mask,MH[0],2], atol=.1)
        self.assertGreaterEqual(proof['validation_frames'], 7)

    def test_depth_without_scale_change_and_stationary_shot_rejected(self):
        s = self.scene
        s.covered[:] = False
        self.assertIsNone(self.travel(False))
        s.p *= np.linspace(.6,1.7,64)[:,None,None]
        self.assertIsNone(self.travel(False))

    def test_measured_path_needs_nearby_anchor_and_bounded_shift(self):
        s = self.scene
        s.p[24:,MH,0] += np.linspace(0.,.14,40)[:,None]
        mask, path, _ = self.travel(True)
        self.assertFalse(mask[s.covered].any())
        np.testing.assert_array_equal(path[s.covered], s.rt[s.covered])
        s.ok[24:37] = False
        self.assertIsNone(self.travel(True))
        s.ok[:] = True
        s.p[24:,MH,0] += .8
        self.assertIsNone(self.travel(True))

    def test_retry_compares_same_frames_even_when_shots_are_renumbered(self):
        previous = SimpleNamespace(camera_valid=np.r_[True,True,False], track_start=27,
                                   shot_ids=np.r_[4,4,5])
        current = SimpleNamespace(camera_valid=np.ones(3,bool), track_start=27,
                                  shot_ids=np.r_[2,2,3])
        old = dict(quality=dict(status='image',degraded=False,fallback_shots=[]))
        new = dict(quality=dict(status='partial',degraded=True,fallback_shots=[3]))
        with patch('flowhmr.multishot.runtime.load_paired_result', return_value=(previous,old)):
            _check_retry_result(None, current, new)
            new['quality']['fallback_shots'] = [2]
            with self.assertRaises(ValueError):
                _check_retry_result(None, current, new)
            current.camera_valid[0] = False
            with self.assertRaisesRegex(ValueError, '失去可用机位'):
                _check_retry_result(None, current, new)


class BackgroundEdgeTest(unittest.TestCase):
    def frames(self, moving, foreground=False):
        result = []
        for t in range(10):
            frame = np.full((320,540,3), 70, np.uint8)
            frame[90+(t*10 if moving else 0):] = 145
            frame[2:14,30:190] = 255
            x = 75+t*18 if foreground else 230
            frame[70:290,x:x+90] = 240
            result.append(long_edge(frame, np.array([x,70,x+90,290]), np.eye(3)))
        return result

    def test_pan_on_plain_surface_with_stationary_title(self):
        self.assertGreater(edge_shift(self.frames(True), 6.), 10.)

    def test_subject_motion_alone_is_not_camera_motion(self):
        self.assertEqual(edge_shift(self.frames(False, True), 6.), 0.)

    def test_interchanging_parallel_lines_and_reversed_polarity(self):
        self.assertEqual(edge_shift([(0.,float(i%2)*40) for i in range(12)], 6.), 0.)
        self.assertEqual(edge_shift([(i%2*np.pi,i*12.) for i in range(11)], 6.), 0.)
        self.assertEqual(edge_shift([None]*12, 6.), 0.)
