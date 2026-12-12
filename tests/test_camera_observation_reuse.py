from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from flowhmr.multishot.runtime import _generation_observations, _observations


class CameraObservationTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.sidecar = self.folder / 'generation.npz'
        self.boxes = np.tile([23, 45, 67, 89], (10, 1))
        self.lens = np.tile(np.eye(3), (10, 1, 1))
        self.frames = np.arange(13, 23)
        self.points = np.ones((10, 70, 3), np.float32)
        self.valid = np.ones(10, bool)
        self.valid[4] = False

    def seed(self, **changes):
        data = dict(boxes=self.boxes, K=self.lens, points=self.points, source_frames=self.frames)
        data.update(changes)
        np.savez(self.sidecar, **data)
        return _generation_observations(self.sidecar, self.boxes, self.lens, 13)

    def observe(self, seed, acquire):
        return _observations(self.folder, 'video.mp4', self.boxes, self.lens, self.valid, 13,
                             acquire, dict(video='A'), lambda: None, lambda *args: None, seed=seed)

    def test_recompute_only_different_lenses_and_invalid_points(self):
        changed = self.lens.copy()
        changed[3:6, 1, 1] = 2.
        self.points[6, 4, 1] = np.nan
        seed = self.seed(K=changed)
        calls = []

        class Reader:
            def set(self, prop, value):
                self.frame = value
                return True

            def read(self):
                self.frame += 1
                return True, np.full((4,4,3), self.frame-1, np.uint8)

            def release(self):
                pass

            def scene_keypoints(self, image, boxes, K, ids):
                calls.append(int(image[0,0,0]))
                return np.full((1,70,3), calls[-1], float)

        with patch('cv2.VideoCapture', return_value=Reader()):
            points, reused = self.observe(seed, lambda: nullcontext(Reader()))
        self.assertFalse(reused)
        self.assertEqual(calls, [16, 18, 19])
        self.assertTrue(np.isnan(points[4]).all())
        np.testing.assert_array_equal(points[[0,3,5,6,7],0,0], [1.,16.,18.,19.,1.])
        self.assertTrue(np.isnan(seed[3:7]).all())
        second, reused = self.observe(seed, lambda: self.fail('cache miss'))
        self.assertTrue(reused)
        np.testing.assert_array_equal(second, points)

    def test_no_cross_track_reuse_or_malformed_input(self):
        for change in (dict(boxes=self.boxes+1), dict(source_frames=self.frames[::-1]),
                       dict(K=self.lens[:1]), dict(points=self.points[:, :69]),
                       dict(points=self.points.astype(int))):
            self.assertIsNone(self.seed(**change))
        self.sidecar.write_bytes(b'unfinished')
        self.assertIsNone(_generation_observations(self.sidecar, self.boxes, self.lens, 13))

    def test_seek_failure_does_not_publish_wrong_frame(self):
        with patch('cv2.VideoCapture') as capture:
            capture.return_value.set.return_value = False
            with self.assertRaisesRegex(ValueError, '14'):
                self.observe(None, lambda: nullcontext(None))
            capture.return_value.read.assert_not_called()
            capture.return_value.release.assert_called_once()
        self.assertFalse((self.folder / 'observations.json').exists())
