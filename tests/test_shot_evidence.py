import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from flowhmr.multishot.runtime import array_digest, digest, registered_shot_inputs


class ShotEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.video = self.root / 'video.mp4'
        self.video.write_bytes(b'paired video')
        self.shots = [dict(id=0, start=0, end=4), dict(id=1, start=4, end=10)]
        self.boxes = np.ones((10, 4))
        self.valid = np.ones(10, bool)
        self.support = self.valid.copy()
        self.support[5] = False
        K = np.tile(np.eye(3, dtype=np.float32), (10, 1, 1))
        K[4:, 0, 0] = 1.5
        poses = np.tile(np.eye(4, dtype=np.float32), (10, 1, 1))
        for shot in self.shots:
            a, b = shot['start'], shot['end']
            np.savez(self.root / f'raw_{7+a}_{6+b}.npz', frame_range=[7+a, 6+b],
                     k_space='original_frame', image_size_hw=[480, 640],
                     K=K[a:b], camera_RT=poses[a:b])
        identity = dict(video=digest(self.video), RT=array_digest(poses), K=array_digest(K),
                        first=7, shots=self.shots, person_boxes=array_digest(self.boxes))
        self.cache = self.root / 'gravity.json'
        self.cache.write_text(json.dumps(dict(identity=identity)))
        obs = dict(video_sha256=identity['video'], boxes=identity['person_boxes'], K=identity['K'],
                   valid=array_digest(self.valid), first=7, method='upstream_scene_keypoints_body_70_v1',
                   observation_support=array_digest(self.support))
        path = self.root / 'observations.npz'
        np.savez(path, points=np.ones((10, 70, 3)))
        path.with_suffix('.json').write_text(json.dumps(dict(identity=obs, sha256=digest(path))))

    def read(self):
        return registered_shot_inputs(self.root, self.video, self.shots, 7, [480, 640],
                                      self.boxes, self.valid, self.support, lambda: None)

    def test_camera_partition_preserves_per_shot_lenses_and_never_rewrites_gravity(self):
        old = self.cache.read_bytes()
        rt, K, points = self.read()
        self.assertEqual(rt.shape, (10, 4, 4))
        self.assertEqual(points.shape, (10, 70, 3))
        np.testing.assert_array_equal(K[:, 0, 0], [1.] * 4 + [1.5] * 6)
        self.assertEqual(self.cache.read_bytes(), old)

    def test_reject_incompatible_video_support_boxes_or_cut(self):
        self.support[5] = True
        self.assertIsNone(self.read())
        self.support[5] = False
        self.boxes[0, 0] = 2.
        self.assertIsNone(self.read())
        self.boxes[0, 0] = 1.
        self.shots[0]['end'] = 5
        self.assertIsNone(self.read())
        self.shots[0]['end'] = 4
        self.video.write_bytes(b'a different recording')
        self.assertIsNone(self.read())

    def test_missing_or_corrupt_camera_never_substitutes_a_neighboring_view(self):
        path = self.root / 'raw_11_16.npz'
        path.write_bytes(b'incomplete')
        self.assertIsNone(self.read())
        path.unlink()
        self.assertIsNone(self.read())
