import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from flowhmr import geocalib_setup, model_sources
from flowhmr.multishot.camera import Camera
from flowhmr.multishot.gravity import MEASUREMENT_REVISION, image_gravity
from flowhmr.multishot.runtime import array_digest, digest
from flowhmr.multishot.partial_camera import recover_cropped_run
from flowhmr.multishot.projection_refinement import refine_projection
from flowhmr.multishot.quality import projection_check
from flowhmr.multishot.recovery import MH
from test_joined_camera import fixed_tracks


class ProjectionRefinementTest(unittest.TestCase):
    def setUp(self):
        data = fixed_tracks(45, 45)
        self.joints = data['joints']
        self.points = data['points']
        self.points[45:57] = self.points[0]
        rt, K = data['rt'], data['K']
        rt[:, :3, :3] = np.diag([1., -1., -1.])
        rt[:, :3, 3] = [0., 1., 3.5]
        rt[:51, 0, 3] += .31
        self.valid = data['valid']
        self.camera = Camera(rt, K, self.valid, np.arange(len(rt))//51, np.array([480, 640]), 120)
        self.report = dict(projection_check=projection_check(self.camera, K, self.points, self.joints, self.valid))

    def refine(self):
        return refine_projection(self.camera, self.camera.K, self.points, self.joints, self.valid,
                                 self.report, check=lambda: None)

    def test_constant_framing_error_corrected_without_moving_camera_or_changing_next_shot(self):
        original = self.joints.copy()
        self.assertEqual(self.report['projection_check']['warning_ranges'], [[120,171]])
        new = self.refine()
        self.assertEqual(self.report['projection_check']['warning_ranges'], [])
        self.assertEqual(self.report['projection_check']['checked_frames'], len(self.valid))
        np.testing.assert_array_equal(new.RT[51:], self.camera.RT[51:])
        np.testing.assert_array_equal(new.K, self.camera.K)
        np.testing.assert_array_equal(self.joints, original)
        self.assertLess(np.ptp(new.centers[:51], axis=0).max(), 1.e-8)
        self.assertEqual(self.report['projection_refinement']['accepted'][0]['validation_frames'], 34)

    def test_gaps_and_background_reference_shots_are_protected(self):
        self.report['background_alignment'] = [dict(shot=1, reference_source_frames=[122, 130])]
        self.assertIs(self.refine(), self.camera)
        self.report.pop('background_alignment')
        self.valid[20] = False
        self.assertIs(self.refine(), self.camera)

    def test_training_only_improvement_is_rejected(self):
        proposal = self.camera.RT[:51].copy()
        proposal[::3, 0, 3] = 0.
        with patch('flowhmr.multishot.projection_refinement._fit', return_value=(proposal, np.zeros(8))):
            self.assertIs(self.refine(), self.camera)

    def test_shorter_warning_must_not_move_to_previously_good_frames(self):
        self.camera.RT[:36, 0, 3] = .5
        self.camera.RT[36:51, 0, 3] = 0.
        self.report['projection_check'] = projection_check(
            self.camera, self.camera.K, self.points, self.joints, self.valid)
        self.assertEqual(self.report['projection_check']['warning_ranges'], [[120, 156]])
        candidate = self.camera.RT[:51].copy()
        candidate[:42, 0, 3] = 0.
        candidate[42:, 0, 3] = .31
        shifted = (candidate, np.zeros(8))
        with patch('flowhmr.multishot.projection_refinement._fit', return_value=shifted) as fit:
            self.assertIs(self.refine(), self.camera)
            self.assertEqual(fit.call_count, 2)
        corrected = candidate.copy()
        corrected[:, 0, 3] = 0.
        with patch('flowhmr.multishot.projection_refinement._fit', side_effect=[shifted, (corrected, np.zeros(8))]):
            self.refine()
        self.assertTrue(self.report['projection_refinement']['accepted'][0]['relative_only'])
        self.assertEqual(self.report['projection_check']['warning_ranges'], [])

    def test_cropped_run_requires_independent_ankles_and_contiguous_support(self):
        rt = self.camera.RT[:36].copy()
        rt[:, 0, 3] = np.linspace(-.12, .12, len(rt))
        points = self.points[:36].copy()
        points[:, :, 0] += rt[:, None, 0, 3]
        points[:, MH[:6], 1] = -5.
        def solve():
            return recover_cropped_run(rt, self.camera.K[:36], self.joints[:36], points,
                self.valid[:36], self.camera.image_size_hw, [0, 1, 0], check=lambda: None)
        result = solve()
        self.assertEqual(len(result[0][0]), 36)
        self.valid[17] = False
        self.assertIsNone(solve())
        self.valid[17] = True
        points[:, MH[10:], 0] += .6
        self.assertIsNone(solve())


class GravityCacheTest(unittest.TestCase):
    def test_only_matching_complete_measurements_survive_a_missing_model(self):
        with TemporaryDirectory() as temp, patch.object(geocalib_setup, 'readiness', return_value='weights_missing') as ready:
            folder = Path(temp)
            video = folder / 'video.mp4'
            video.write_bytes(b'original')
            rt = np.eye(4)[None]
            lens = np.eye(3)[None]
            shots = [dict(id=0, start=0, end=1)]
            support = np.array([True])
            identity = dict(video=digest(video), RT=array_digest(rt), K=array_digest(lens), shots=shots,
                            first=12, observation_support=array_digest(support),
                            weights=model_sources.PUBLIC_ASSETS['geocalib'][0].sha256,
                            source_revision=geocalib_setup.SOURCE_REVISION, measurement_revision=MEASUREMENT_REVISION)
            row = dict(mean_world_up=[0., -1., 0.], dispersion_max_deg=1., sampled_source_frames=[12])

            def read(measurements):
                data = dict(identity=identity, shots=measurements)
                (folder / 'gravity.json').write_text(json.dumps(data), encoding='utf8')
                diagnostics = {}
                result = image_gravity(video, rt, lens, shots, 12, folder, 'cpu', lambda: None, lambda *_: None,
                                       observation_support=support, diagnostics=diagnostics)
                if not result:
                    self.assertEqual(diagnostics['reason'], 'weights_missing')
                return result

            self.assertEqual(read({0: row}), {0: row})
            ready.assert_not_called()
            self.assertEqual(read({}), {})
            self.assertEqual(read({0: dict(row, mean_world_up=[0, 0, 0])}), {})
            self.assertEqual(read({0: dict(row, dispersion_max_deg=float('nan'))}), {})
            self.assertEqual(read([]), {})
            support[0] = False
            self.assertEqual(read({0: row}), {})
            support[0] = True
            video.write_bytes(b'replaced')
            self.assertEqual(read({0: row}), {})
            self.assertEqual(ready.call_count, 6)
