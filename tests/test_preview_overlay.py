"""Source preview cache identity and pixel geometry tests (no models required)."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import numpy as np

from flowhmr.multishot.camera import Camera
from flowhmr.multishot.preview_overlay import preview_overlay
from flowhmr.multishot.runtime import array_digest, digest, publish_camera


class PreviewOverlayTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for sub in ('input', 'mesh', 'camera'):
            (self.root / sub).mkdir()
        self.video = self.root / 'input/input_30fps.mp4'
        self.video.write_bytes(b'canonical')
        self.job = dict(status='done', params={'static_camera': True}, track_range=[12, 15], video_size=[640, 480])
        self.hw = np.array([480, 640])
        self.valid = np.array([True, True, False, True])
        self.boxes = np.tile([10., 20., 400., 460.], (4, 1))
        self.K = np.tile([[100., 0, 320], [0, 100., 240], [0, 0, 1]], (4, 1, 1))
        self.points = np.tile([1., 1., 2.], (4, 70, 1))
        self.points[0, 5] = [-100., 0., 1.]  # offscreen
        self.points[0, 6] = [0., 0., -1.]    # behind camera
        np.savez(self.root / 'input/input_bbox.npz', start_end=[12, 15], bbox=self.boxes,
                 observed_frames=[12, 14, 15])
        np.savez(self.root / 'input/input_static_camera.npz', K=self.K, frame_range=[12, 15],
                 k_space='original_frame', image_size_hw=self.hw)
        np.savez(self.root / 'motion.npz', trans=np.zeros((4, 3)), valid_frames=self.valid)
        self.motion = digest(self.root / 'motion.npz')
        self.sidecar = self.root / 'input/input_sam3d_feat_static.pt.observations.npz'
        self.generation()

    def generation(self, **changes):
        fields = dict(points=self.points, K=self.K, boxes=self.boxes, source_frames=np.arange(12, 16))
        np.savez(self.sidecar, **{**fields, **changes})

    def read(self):
        return preview_overlay(self.root, self.job)

    def paired(self):
        K = self.K.copy()
        K[:, 0, 0] = 200.
        camera = Camera(np.tile(np.eye(4), (4, 1, 1)), K, np.array([True, True, False, False]),
                        np.zeros(4, dtype=int), self.hw, 12)
        publish_camera(self.root / 'camera', camera, dict(motion_sha256=self.motion, source={}))
        joints = np.tile(np.array([1., 0., 2.], dtype='<f4'), (4, 52, 1))
        joints.tofile(self.root / 'mesh/joints.bin')
        info = dict(version=2, frames=4, identity=dict(motion_sha256=self.motion))
        (self.root / 'mesh/inspection.json').write_text(json.dumps(info))

    def test_lenses_are_independent_and_gaps_are_not_interpolated(self):
        self.assertIsNone(self.read()['projected'])
        self.paired()
        data = self.read()
        self.assertEqual(data['start'], 12)
        self.assertEqual(data['observed'][0][:3], [None, None, [370., 290.]])
        self.assertEqual(data['projected'][0][:3], [None, None, [420., 240.]])
        self.assertEqual(data['observed'][1:3], [[None]*12]*2)
        self.assertEqual(data['observed'][3][0], [370., 290.])
        self.assertEqual(data['projected'][3], [None]*12)
        json.dumps(data, allow_nan=False)

    def test_mismatched_generation_data_and_no_measurements(self):
        for values in (dict(boxes=self.boxes+1), dict(K=self.K*2), dict(source_frames=np.arange(4)),
                       dict(points=self.points[:3]), dict(points=self.points*np.nan)):
            self.generation(**values)
            self.assertIsNone(self.read(), values.keys())
        self.sidecar.write_bytes(b'truncated')
        self.assertIsNone(self.read())
        self.sidecar.unlink()
        self.assertIsNone(self.read())

    def test_stale_skeleton_or_camera_never_shown(self):
        self.paired()
        (self.root / 'mesh/inspection.json').write_text('{}')
        self.assertIsNone(self.read()['projected'])
        np.savez(self.root / 'motion.npz', trans=np.ones((4, 3)), valid_frames=self.valid)
        self.assertIsNone(self.read())

    def test_camera_cache_is_bound_to_original_video_and_boxes(self):
        self.sidecar.unlink()
        packet = self.root / 'camera/observations.npz'
        np.savez(packet, points=self.points)
        identity = dict(first=12, video_sha256=digest(self.video), boxes=array_digest(self.boxes),
                        K=array_digest(self.K), valid=array_digest(self.valid),
                        method='upstream_scene_keypoints_body_70_v1')
        proof = dict(identity=identity, sha256=digest(packet))
        packet.with_suffix('.json').write_text(json.dumps(proof))
        self.assertIsNotNone(self.read())
        self.video.write_bytes(b'different')
        self.assertIsNone(self.read())
        self.video.write_bytes(b'canonical')
        np.savez(packet, points=self.points*2)
        self.assertIsNone(self.read())

    def test_linked_packet_validates_digest_offset_and_support(self):
        folder = self.root / 'input/linked'
        folder.mkdir()
        path = folder / 'camera_inputs.npz'
        for first in (12, 13):
            np.savez(path, track_start=first, observed_frames=[15], valid=self.valid, points=self.points,
                     K=self.K, image_size_hw=self.hw)
            proof = dict(motion_sha256=self.motion, video_sha256=digest(self.video), sha256=digest(path))
            path.with_suffix('.json').write_text(json.dumps(proof))
            if first == 12:
                self.assertEqual(self.read()['observed'][0], [None]*12)
            else:
                self.assertIsNone(self.read())

    def test_scene_or_missing_data_cannot_use_solo_projection(self):
        self.paired()
        self.job.update(person_batch='group')
        self.assertIsNone(self.read()['projected'])
        self.job.update(video_size=[480, 640])
        self.assertIsNone(self.read())
        self.job.update(status='running', video_size=[640, 480])
        self.assertIsNone(self.read())

    def test_source_ranges_are_half_open_and_do_not_modify_files(self):
        self.job.update(shot_linking_report=dict(unobserved_source_ranges=[[12, 15]]))
        def snapshot():
            return {f: (digest(f), f.stat().st_mtime_ns) for f in self.root.rglob('*') if f.is_file()}

        before = snapshot()
        data = self.read()
        self.assertEqual(data['observed'][:3], [[None]*12]*3)
        self.assertEqual(data['observed'][3][0], [370., 290.])
        self.assertEqual(snapshot(), before)
