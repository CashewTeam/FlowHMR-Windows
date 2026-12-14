from unittest import TestCase

import numpy as np

from flowhmr.multishot.recovery import recover_camera
from flowhmr.multishot.quality import camera_coverage
from test_joined_camera import fixed_tracks


class JoinedRecoveryTest(TestCase):
    def fixture(self):
        args = fixed_tracks(58,32)
        args['joints'][-32:,:,0] += 1.45
        args['joined_fragments'] = [dict(start=120,end=177,track_id=1),
                                    dict(start=190,end=221,track_id=2)]
        return args

    def test_explicit_disjoint_join_recovers_both_origins_without_filling_gap(self):
        args = self.fixture()
        original = args['joints'].copy()
        camera, report = recover_camera(**args)
        np.testing.assert_array_equal(camera.camera_valid,args['observation_support'])
        np.testing.assert_array_equal(args['joints'],original)
        for sl in (slice(0,58),slice(70,102)):
            self.assertLess(np.ptp(camera.centers[sl], axis=0).max(),1e-6)
        verified = [s for s in report['shots'] if 'joined_fragment_validated' in s['labels']]
        self.assertEqual(len(verified),1)
        self.assertEqual(verified[0]['source_frames'],[70,102])
        self.assertGreaterEqual(verified[0]['validation_frames'],7)
        coverage = camera_coverage(camera,dict(visible_ranges=[[120,178],[190,222]]))
        self.assertEqual(coverage['missing_motion_ranges'],[[178,190]])
        self.assertEqual(coverage['camera_only_gaps'],[])
        self.assertEqual(camera_coverage(camera,dict(visible_ranges=[[120,222]]))['camera_only_gaps'],[[178,190]])

    def test_overlap_or_short_interruption_cannot_authorize_second_pivot(self):
        for start in (170,178,180):
            args = self.fixture()
            args['joined_fragments'][1]['start'] = start
            camera,_ = recover_camera(**args)
            self.assertFalse(camera.camera_valid[70:].any())

    def test_conflicting_held_out_poses_do_not_pass(self):
        args = self.fixture()
        args['joints'][71::2,:,0] += 1.2
        camera,_ = recover_camera(**args)
        self.assertFalse(camera.camera_valid[70:].any())

    def test_compatible_join_does_not_introduce_a_second_coordinate_system(self):
        args = self.fixture()
        args['joints'][-32:,:,0] -= 1.45
        camera, report = recover_camera(**args)
        self.assertFalse(any('joined_fragment_validated' in row['labels'] for row in report['shots']))
        self.assertLess(np.ptp(camera.centers[camera.camera_valid],axis=0).max(),1e-6)


    def test_shared_optimizer_failure_still_checks_disjoint_observations(self):
        from unittest.mock import patch
        args = self.fixture()
        with patch('flowhmr.multishot.recovery.fit_shot', side_effect=ValueError('no shared fit')):
            camera, report = recover_camera(**args)
        np.testing.assert_array_equal(camera.camera_valid, args['observation_support'])
        self.assertEqual(sum('joined_fragment_validated' in r['labels'] for r in report['shots']),2)

    def test_refit_corrects_an_offset_without_following_the_performer(self):
        from flowhmr.multishot.partial_camera import _refit_joined_fixed
        args = fixed_tracks(58,32)
        select = slice(0,58)
        rt, K, joints, points = (args[key][select] for key in ('rt','K','joints','points'))
        prior = rt.copy()
        prior[:,:3,:3] = np.diag([1.,-1.,-1.])
        prior[:,:3,3] = [.4,1.,3.5]
        solved, proof = _refit_joined_fixed(rt,K,joints,points,(480,640),np.array([0,-1,0]),
                                            prior, lambda: None)
        self.assertLess(proof['validation_error_fraction'], .01)
        self.assertLess(np.ptp(solved, axis=0).max(),1e-6)
        self.assertIsNone(_refit_joined_fixed(rt,K,joints,points,(480,640),np.array([0,-1,0]),
                                               solved, lambda: None))
