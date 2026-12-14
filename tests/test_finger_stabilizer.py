"""Check the actual representation consumed by the SMPL-H pose decoder."""
import unittest
from unittest.mock import patch

import numpy as np
import torch
from scipy.spatial.transform import Rotation

from flowhmr.utils import runtime_hand_stabilizer as runtime


class FingerStabilizerTests(unittest.TestCase):
    def setUp(self):
        n = 9
        # Constant, asymmetric rotations detect swapped rows even when smoothing
        # does nothing. Build the model's 3x2 layout independently of the encoder.
        vectors = np.random.default_rng(31).uniform(-0.55, 0.55, size=(52, 3))
        matrices = Rotation.from_rotvec(vectors).as_matrix()
        self.matrices = np.repeat(matrices[None], n, axis=0)
        self.pose = torch.tensor(self.matrices[..., :2].reshape(1, n, 52, 6), dtype=torch.float32)
        self.output = {"rot6d": self.pose.clone(), "local_joints_positions": object()}
        self.hand = {"info": {"proj_span": np.full(n, 60.0)}, "occlusion": np.ones(n),
                     "velocity": np.zeros((n, 3))}
        self.valid = np.zeros((n, 2), bool)
        self.valid[::4] = True
        self.sparse = {"valid": self.valid, "rotations": self.matrices[:, 22:].reshape(n, 2, 15, 3, 3)}

    def run_smoother(self, **kwargs):
        with patch.object(runtime, "_load_boxes", return_value=np.zeros((9, 2, 4))), \
                patch.object(runtime, "_hand_context", return_value=[self.hand, self.hand]):
            return runtime.stabilize_final_fingers(self.output, "unused", object(), preset="strong", **kwargs)

    def test_constant_finger_rotations_survive_dense_and_sparse_smoothing(self):
        for sparse in (False, True):
            with self.subTest(sparse=sparse):
                args = {"infer_mask": self.valid, "sparse": self.sparse} if sparse else {}
                result, info = self.run_smoother(**args)
                self.assertEqual(info["status"], "applied")
                self.assertEqual(info["sparse"], sparse)
                torch.testing.assert_close(result["rot6d"], self.pose, rtol=0, atol=1e-4)
                self.assertTrue(torch.equal(result["rot6d"][:, :, :22], self.pose[:, :, :22]))
                self.assertTrue(torch.equal(result["body_rot6d"], result["rot6d"][:, :, 1:]))
                self.assertNotIn("local_joints_positions", result)
                self.assertTrue(torch.equal(self.output["rot6d"], self.pose))

    def test_preserve_input_with_zero_or_one_usable_hand_sample(self):
        mask = np.zeros_like(self.valid)
        mask[0, 1] = True
        self.sparse["rotations"][:] = np.eye(3)
        result, info = self.run_smoother(infer_mask=mask, sparse=self.sparse)
        self.assertEqual([side["inferred"] for side in info["weights"]], [0, 1])
        self.assertTrue(torch.equal(result["rot6d"], self.pose))

    def test_auto_distinguishes_a_steady_pan_from_an_isolated_bad_crop(self):
        # Even a fast, smooth pass across the image should keep full confidence.
        boxes = np.tile([[10., 10., 70., 70.], [10., 200., 70., 260.]], (9, 1, 1))
        boxes[:, 0, ::2] += np.arange(9)[:, None] * 40
        boxes[4, 0, 1::2] += 100
        boxes[7, 0] = 0
        joints = np.zeros((9, 52, 3))
        with patch.object(runtime, "_joints_from_output", return_value=joints):
            left, right = runtime._hand_context(self.output, boxes, object(), 30., runtime.PRESETS["auto"])
        np.testing.assert_allclose(left["occlusion"][:3], 1.)
        self.assertLess(left["occlusion"][4], 0.25)
        self.assertLess(left["irls_delta"][4], left["irls_delta"][2])
        self.assertAlmostEqual(left["irls_delta"][7], 0.15)
        np.testing.assert_allclose(right["irls_delta"], 0.25)
        np.testing.assert_allclose(right["occlusion"], 1.)

    def test_auto_overlap_and_small_hands_in_dense_and_sparse_motion(self):
        boxes = np.tile([[10., 10., 70., 70.], [100., 100., 160., 160.]], (9, 1, 1))
        boxes[3:6, 0] = boxes[3:6, 1]
        boxes[7, 0] = [36., 36., 44., 44.]
        with patch.object(runtime, "_load_boxes", return_value=boxes), \
                patch.object(runtime, "_joints_from_output", return_value=np.zeros((9, 52, 3))):
            hands = runtime._hand_context(self.output, boxes, object(), 30., runtime.PRESETS["auto"])
            for hand in hands:
                self.assertLess(hand["occlusion"][4], 0.05)
                self.assertLess(hand["irls_delta"][4], 0.16)
            self.assertLess(hands[0]["irls_delta"][7], hands[1]["irls_delta"][7])
            mask, _ = runtime.select_hamer_mask(self.output, "unused", object())
            self.assertFalse(mask[4].any())
            for kwargs in ({}, {"infer_mask": self.valid, "sparse": self.sparse}):
                result, report = runtime.stabilize_final_fingers(self.output, "unused", object(), **kwargs)
                self.assertEqual(report["preset"], "auto")
                torch.testing.assert_close(result["rot6d"], self.pose, rtol=0, atol=1e-4)

    def test_disabled_and_short_clips_keep_original(self):
        self.assertIs(self.run_smoother(strength=0)[0], self.output)
        for n in (1, 2):
            self.output["rot6d"] = self.pose[:, :n]
            self.assertIs(self.run_smoother()[0], self.output)
