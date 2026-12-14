from types import SimpleNamespace
import unittest

import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.camera import project
from flowhmr.multishot.wrist_alignment import (
    ARM_BLEND_STEP, ARM_UPDATE_STEP, WRIST_CORRECTION_ACCEL,
    _continuous_arm_solution, _smooth_arm_updates, correct_wrists,
)


def camera(count):
    return SimpleNamespace(
        K=np.tile([[600., 0., 320.], [0., 600., 240.], [0., 0., 1.]], (count, 1, 1)),
        RT=np.tile(np.eye(4), (count, 1, 1)),
        image_size_hw=(480, 640),
        camera_valid=np.ones(count, dtype=bool),
    )


class ArmResidualTest(unittest.TestCase):
    def bent_arm(self, swivel):
        count = len(swivel)
        cam = camera(count)
        poses = np.zeros((count, 52, 3))
        joints = np.zeros_like(poses)
        joints[:, [16, 18, 20]] = [[0., 0., 3.], [.3, 0., 3.], [.3, .3, 3.]]
        world = np.tile(np.eye(3), (count, 52, 1, 1))
        parents = np.zeros(52, dtype=int)
        parents[18] = 16
        # A small turn at the shoulder plus a swivel around the shoulder-wrist
        # axis leaves the hand close to its target while moving the elbow.
        turn = Rotation.from_rotvec([0., 0., .08])
        pole = Rotation.from_rotvec(swivel[:, None] * np.array([1., 1., 0.]) / np.sqrt(2.))
        points = np.zeros((count, 70, 3))
        points[:, 5] = joints[:, 16]
        points[:, 7] = points[:, 5] + (turn * pole).apply([.3, 0., 0.])
        points[:, 62] = points[:, 5] + turn.apply([.3, .3, 0.])
        fit = correct_wrists(poses, joints, world, parents, points, cam.K, cam, cam.camera_valid,
                             [dict(start=0, end=count)])
        return fit, points

    def test_persistent_elbow_offset_supports_small_wrist_correction(self):
        (result, mask, before, after), points = self.bent_arm(np.full(12, 1.2))
        self.assertTrue(mask[:, 0].all())
        self.assertTrue((after[:, 0] < .5 * before[:, 0]).all())
        elbow = points[:, 5] + Rotation.from_rotvec(result[:, 16]).apply([.3, 0., 0.])
        np.testing.assert_allclose(elbow, points[:, 7], atol=.01)
        np.testing.assert_array_equal(np.delete(result, [16, 18], axis=1), 0.)

    def test_single_bad_elbow_does_not_promote_a_weak_fit(self):
        swivel = np.zeros(12)
        swivel[6] = 1.2
        (result, mask, _, _), _ = self.bent_arm(swivel)
        self.assertFalse(mask.any())
        np.testing.assert_array_equal(result, 0.)

    def test_filter_respects_cuts_gaps_and_original_proposal(self):
        delta = np.zeros((12, 2, 3))
        delta[:4, 0, 0] = .06
        delta[4:8, 0, 0] = -.06
        delta[9:, 0, 0] = .04
        valid = np.ones(len(delta), dtype=bool)
        valid[8] = False
        original = delta.copy()
        updates = _smooth_arm_updates(delta, valid, [(0, 4), (4, 12)])
        np.testing.assert_allclose(updates, original)
        np.testing.assert_array_equal(delta, original)

    def test_small_alternating_noise_does_not_erase_a_sustained_turn(self):
        count = 40
        cam = camera(count)
        local = np.tile(np.eye(3), (count, 2, 1, 1))
        chain = np.tile([[0., 0., 3.], [.3, 0., 3.], [.6, 0., 3.]], (count, 1, 1))
        delta = np.zeros((count, 2, 3))
        delta[:, 0, 2] = .4 + .035 * (-1.) ** np.arange(count)
        target = chain[:, 0] + Rotation.from_rotvec(delta[:, 0]).apply([.6, 0., 0.])
        observed = project(cam.RT, cam.K, target[:, None])[0][:, 0]
        before = np.linalg.norm(observed - [440., 240.], axis=1)
        frames, rotations, residual = _continuous_arm_solution(
            local, delta, cam.camera_valid, chain, local, local[:, 0], cam, observed, before,
            np.zeros(count, dtype=int), lambda: None,
        )
        np.testing.assert_array_equal(frames, np.arange(count))
        self.assertLess(residual.max(), 6.)
        steps = Rotation.from_matrix(rotations[:, 0]).as_rotvec()
        self.assertLessEqual(np.linalg.norm(np.diff(steps, axis=0), axis=1).max(),
                             ARM_UPDATE_STEP + ARM_BLEND_STEP)
        displacement = .6 * rotations[:, 0, :, 0] - [.6, 0., 0.]
        accel = np.linalg.norm(np.diff(displacement, n=2, axis=0), axis=1)
        self.assertLessEqual(accel.max(), .6 * WRIST_CORRECTION_ACCEL + 1e-6)


if __name__ == '__main__':
    unittest.main()
