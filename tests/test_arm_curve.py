import unittest

import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.arm_curve import fit_curve
from flowhmr.multishot.camera import Camera, project
from flowhmr.multishot.wrist_alignment import (
    ARM_BLEND_STEP, ARM_UPDATE_STEP, WRIST_CORRECTION_ACCEL,
    _continuous_arm_solution, _limit_curve,
)


def curve(turns, active, shots, check=lambda: None):
    n = len(active)
    local = np.tile(np.eye(3), (n, 2, 1, 1))
    chain = np.tile([[0., 0., 3.], [.3, 0., 3.], [.6, 0., 3.]], (n, 1, 1))
    return fit_curve(local, turns, active, chain, local[:, 0], np.diff(chain, axis=1), shots,
                     WRIST_CORRECTION_ACCEL, ARM_UPDATE_STEP + ARM_BLEND_STEP, check)


class ArmCurveTest(unittest.TestCase):
    def test_missing_wrist_and_cut_do_not_leak_rotation(self):
        n = 36
        active = np.ones(n, bool)
        active[12] = False
        shots = np.arange(n) // 24
        delta = np.zeros((n, 2, 3))
        delta[13:24, 1, 2] = np.linspace(.25, 1., 11)
        fit = curve(delta, active, shots)
        np.testing.assert_array_equal(fit[:13], 0.)
        np.testing.assert_array_equal(fit[24:], 0.)
        self.assertGreater(np.max(fit[13:24]), .4)

    def test_large_and_alternating_updates_obey_step_limit(self):
        rng = np.random.default_rng(49)
        for n in (3, 45, 2500):
            delta = rng.uniform(-2., 2., (n, 2, 3))
            active = rng.random(n) > .1
            weights = _limit_curve(delta, active, rng.uniform(.4, 1., n))
            np.testing.assert_array_equal(weights[~active], 0.)
            change = np.diff(delta * weights[:, None, None], axis=0)
            self.assertLessEqual(np.linalg.norm(change, axis=-1).max(), ARM_BLEND_STEP + ARM_UPDATE_STEP + 1.e-8)

    def test_short_or_cancelled_path(self):
        self.assertIsNone(curve(np.zeros((2, 2, 3)), np.ones(2, bool), np.zeros(2, int)))

        def cancel():
            raise InterruptedError()

        with self.assertRaises(InterruptedError):
            curve(np.zeros((14, 2, 3)), np.ones(14, bool), np.zeros(14, int), cancel)

    def test_long_path_retains_constant_correction_at_block_seam(self):
        n = 4130
        delta = np.zeros((n, 2, 3))
        delta[:, 0, 2] = .2
        fitted = curve(delta, np.ones(n, bool), np.zeros(n, int))
        np.testing.assert_allclose(fitted, delta, atol=1.e-7)

    def test_fast_bend_keeps_bones_acceleration_and_peak(self):
        n = 52
        cam = Camera(np.tile(np.eye(4), (n, 1, 1)), np.tile([[600., 0., 320.], [0., 600., 240.],
                                                            [0., 0., 1.]], (n, 1, 1)),
                     np.ones(n, bool), np.zeros(n, int), np.array([480, 640]), 0)
        chain = np.tile([[0., 0., 3.], [.3, 0., 3.], [.6, 0., 3.]], (n, 1, 1))
        local = np.tile(np.eye(3), (n, 2, 1, 1))
        active = np.ones(n, bool)
        active[20:23] = False
        delta = np.zeros((n, 2, 3))
        delta[:, 1, 2] = 1.6 * np.exp(-((np.arange(n)-16)/4.)**2)
        delta[~active] = 0.
        goal = chain.copy()
        goal[:, 2] = chain[:, 1] + Rotation.from_rotvec(delta[:, 1]).apply([.3, 0., 0.])
        measured = project(cam.RT, cam.K, goal[:, 1:])[0]
        error = np.linalg.norm(project(cam.RT, cam.K, chain)[0][:, 2]-measured[:, 1], axis=1)
        args = (local, delta, active, chain, local, local[:, 0], cam, measured[:, 1], error,
                cam.shot_ids, lambda: None)
        old = _continuous_arm_solution(*args)
        new = _continuous_arm_solution(*args, measured=measured)
        previous, current = error.copy(), error.copy()
        previous[old[0]], current[new[0]] = old[2], new[2]
        self.assertLessEqual(current.max(), previous.max() + 1.e-5)
        self.assertLess(current.mean(), previous.mean())
        result = local.copy()
        result[new[0]] = new[1]
        np.testing.assert_array_equal(result[~active], local[~active])
        elbow = chain[:, 0] + .3 * result[:, 0, :, 0]
        wrist = elbow + .3 * (result[:, 0] @ result[:, 1])[:, :, 0]
        np.testing.assert_allclose(np.linalg.norm(wrist-elbow, axis=1), .3, atol=1.e-8)
        accel = np.linalg.norm(np.diff(wrist-chain[:, 2], n=2, axis=0), axis=1)
        self.assertLessEqual(accel.max(), .6 * WRIST_CORRECTION_ACCEL + 1.e-6)
