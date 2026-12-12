from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from flowhmr.multishot import runtime
from flowhmr.multishot.shared import build_shared_camera
from flowhmr.multishot.timeline import source_body_visibility


class SharedCameraInputTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.camera = self.root / 'camera'
        self.camera.mkdir()
        runtime.save_npz(self.root / 'motion.npz', people=2)
        self.packet = self.camera / 'shared-frame.npz'
        self.data = dict(RT=np.tile(np.eye(4), (6, 1, 1)), K=np.tile(np.eye(3), (6, 1, 1)),
                         camera_valid=np.ones(6, bool), image_size_hw=[480, 640], track_start=20,
                         joints=np.zeros((6, 52, 3)))
        self.proof = dict(version=1, motion_sha256=runtime.digest(self.root / 'motion.npz'))

    def write(self):
        runtime.save_npz(self.packet, **self.data)
        runtime.save_json(self.packet.with_suffix('.json'), dict(self.proof, sha256=runtime.digest(self.packet)))

    def per_shot(self):
        rt = self.data['RT'].copy()
        rt[3:, 0, 3] = 1.25
        self.data.update(scene_RT=rt, shot_ids=[0, 0, 0, 1, 1, 1])
        self.proof.update(version=2, source='per_shot_group_scene_fit',
                          shots=[dict(shot=0, start=20, end=23), dict(shot=1, start=23, end=26)],
                          visible_ranges=[[20, 22], [24, 26]])
        self.write()

    def test_global_alignment_still_transforms_camera_once(self):
        self.data.update(world_rotation=np.eye(3), world_scale=2., world_translation=[1., 2., 3.])
        self.write()
        build_shared_camera(self.root)
        camera, report = runtime.load_paired_result(self.root)
        np.testing.assert_allclose(camera.centers, np.tile([1., 2., 3.], (6, 1)))
        self.assertEqual(report['world_scale'], 2.)

    def test_per_shot_camera_preserves_visibility_and_absolute_cuts_on_retry(self):
        self.per_shot()
        for retry in (False, True):
            build_shared_camera(self.root, preserve_previous=retry)
            camera, report = runtime.load_paired_result(self.root)
            np.testing.assert_array_equal(camera.RT, self.data['scene_RT'])
            np.testing.assert_array_equal(camera.shot_ids, self.data['shot_ids'])
            self.assertEqual(camera.track_start, 20)
            self.assertEqual(source_body_visibility(camera, report), [True, True, False, False, True, True])
            self.assertFalse(report['motion_changed'])

    def test_bad_cut_or_incomplete_data_never_replaces_paired_camera(self):
        self.per_shot()
        build_shared_camera(self.root)
        original = runtime.digest(self.camera / 'camera.npz')
        for fault in ('cuts', 'matrix', 'timeline', 'visibility', 'version', 'checksum'):
            with self.subTest(fault=fault):
                self.per_shot()
                if fault == 'cuts':
                    self.data['shot_ids'][2] = 1
                elif fault == 'matrix':
                    del self.data['scene_RT']
                elif fault == 'timeline':
                    self.proof['shots'][1]['end'] = 25
                elif fault == 'visibility':
                    self.proof['visible_ranges'] = [[0, 26]]
                elif fault == 'version':
                    self.proof['version'] = 3
                self.write()
                if fault == 'checksum':
                    self.packet.write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    build_shared_camera(self.root, preserve_previous=True)
                self.assertEqual(runtime.digest(self.camera / 'camera.npz'), original)
