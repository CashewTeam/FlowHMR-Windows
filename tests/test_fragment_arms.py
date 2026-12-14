import unittest
from unittest.mock import patch

import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.alignment import MH
from flowhmr.multishot.fragment_arms import align_fragment_arms
from flowhmr.multishot.wrist_alignment import ARM_BLEND_STEP, ARM_UPDATE_STEP, WRIST_CORRECTION_ACCEL
import test_consensus_camera as fixtures


class FragmentArmTest(unittest.TestCase):
    def setUp(self):
        s = self.scene = fixtures.ConsensusCameraTest()
        s.setUp()
        self.motion = dict(poses=np.zeros_like(s.j))
        self.world = np.tile(np.eye(3), (64,52,1,1))
        self.parents = np.arange(52)-1
        self.parents[16:22] = [13,14,16,17,18,19]
        self.shots = [dict(start=0,end=32),dict(start=32,end=64)]
        self.support = s.ok.copy()

    def solve(self, check=lambda: None):
        s = self.scene
        with patch('flowhmr.multishot.fragment_arms.motion_skeleton',
                   return_value=(s.j,self.world,self.parents)):
            return align_fragment_arms(self.motion, None, s.p, s.K, self.support, s.ok,
                                       self.shots, s.hw, check)

    def rotate_arm(self, frames, angle=.75):
        s = self.scene
        arm = s.p[frames][:,MH[[0,2,4]]].copy()
        rot = Rotation.from_rotvec([0.,0.,angle]).as_matrix()
        arm = (arm-arm[:,:1]) @ rot.T + arm[:,:1]
        s.p[np.ix_(np.arange(len(s.p))[frames], MH[[0,2,4]])] = arm

    def test_correction_does_not_follow_a_one_frame_identity_jump(self):
        self.rotate_arm(slice(2,16), 1.1)
        self.rotate_arm(slice(16,30), -1.1)
        _, changed, _ = self.solve()
        self.assertFalse(changed[15:17].any())
        self.assertTrue(changed[:15,0].any())
        self.assertTrue(changed[17:30,0].any())

    def test_translating_camera_does_not_pull_aligned_arms(self):
        self.scene.p[:,:,0] += np.linspace(0.,.35,64)[:,None]
        poses, mask, _ = self.solve()
        self.assertFalse(mask.any())
        np.testing.assert_array_equal(poses,self.motion['poses'])

    def test_one_bad_observation_missing_data_and_repeated_pose(self):
        self.rotate_arm(slice(10,11))
        self.assertFalse(self.solve()[1].any())
        self.rotate_arm(slice(33,55))
        self.support[33:55] = False
        self.assertFalse(self.solve()[1].any())

    def test_fk_follows_supported_arm_and_preserves_cut_gap_and_all_other_joints(self):
        s = self.scene
        self.rotate_arm(slice(3,61))
        self.support[12:15] = False
        s.ok[42:45] = False
        poses, changed, reference = self.solve()
        self.assertTrue(changed[:,0].any())
        self.assertFalse(changed[:,1].any())
        other = np.ones(52,bool)
        other[[16,18]] = False
        np.testing.assert_array_equal(poses[:,other], self.motion['poses'][:,other])
        np.testing.assert_array_equal(reference, s.j[:,18:22])
        self.assertFalse(changed[~self.support | ~s.ok].any())
        self.assertFalse(changed[30:34].any())
        rotations = Rotation.from_rotvec(poses[:,[16,18]].reshape(-1,3)).as_matrix().reshape(64,2,3,3)
        upper = s.j[:,18]-s.j[:,16]
        lower = s.j[:,20]-s.j[:,18]
        elbow = s.j[:,16] + (rotations[:,0] @ upper[:,:,None])[:,:,0]
        wrist = elbow + (rotations[:,0] @ rotations[:,1] @ lower[:,:,None])[:,:,0]
        target = (s.p[:,MH[4]] - s.rt[0,:3,3]) @ s.rt[0,:3,:3]
        after = np.linalg.norm(wrist-target,axis=1)
        before = np.linalg.norm(s.j[:,20]-target,axis=1)
        self.assertLess(after.mean(), before.mean())
        added = np.linalg.norm(np.diff(wrist-s.j[:,20],n=2,axis=0),axis=1)
        length = np.linalg.norm(upper[0])+np.linalg.norm(lower[0])
        self.assertLessEqual(added.max(),WRIST_CORRECTION_ACCEL*length+1e-6)
        steps = np.linalg.norm(np.diff(poses,axis=0),axis=2)
        self.assertLessEqual(steps.max(), ARM_UPDATE_STEP+ARM_BLEND_STEP+1e-6)

    def test_cancel_stops_before_arm_fit(self):
        def cancel():
            raise InterruptedError()
        with self.assertRaises(InterruptedError):
            self.solve(cancel)
