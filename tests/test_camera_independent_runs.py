from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import warnings

import numpy as np
from scipy.spatial.transform import Rotation

from flowhmr.multishot.background_camera import recover_entry_exit
from flowhmr.multishot.camera import Camera, project
from flowhmr.multishot.camera_vmd import KEY, export_camera_vmd
from flowhmr.multishot.partial_camera import recover_supported_run
from flowhmr.multishot.recovery import recover_camera, MH
from flowhmr.multishot.timeline import source_body_visibility
from test_joined_camera import fixed_tracks


class IndependentRunTest(unittest.TestCase):
    def test_identity_export_is_exact_and_animated_offsets_preserve_pixels(self):
        args = fixed_tracks(50, 50)
        rt = args['rt']
        # Model the finite-precision rotation stored by a camera estimator.
        rt[:, :3, :3] = Rotation.from_euler('xyz', [.2,.13,-.1]).as_matrix().astype('f4')
        rt[:, :3, 3] = [1.,.5,5.]
        cam = Camera(rt, args['K'], args['valid'], np.zeros(len(rt), int), np.array([480,640]), 120)
        identity = cam.transformed()
        np.testing.assert_array_equal(identity.RT, cam.RT)
        self.assertFalse(np.shares_memory(identity.RT, cam.RT))
        pixels, _ = project(cam.RT, cam.K, args['joints'])
        for delta in (np.array([.1,.2,-.3]), np.random.default_rng(6).normal(size=(len(rt),3))):
            moved = cam.transformed(1.3, delta)
            translated = args['joints']*1.3 + np.broadcast_to(delta, (len(rt),3))[:, None]
            actual, _ = project(moved.RT, moved.K, translated)
            np.testing.assert_allclose(actual, pixels, atol=1.e-10, rtol=0.)

    def test_background_before_entry_does_not_reveal_unobserved_body(self):
        args = fixed_tracks(50,50)
        n = len(args['rt'])
        visible = np.arange(n) >= 21
        camera = Camera(args['rt'], args['K'], visible, np.zeros(n, int), np.array([480,640]), 120)
        report = dict(shots=[dict(source_frames=[0,21], labels=['no_observation']),
                             dict(source_frames=[21,n], labels=['trusted'])],
                      source=dict(observation_support=dict(ranges=[[120,120+n]])))
        evidence = [dict(source_frames=[125,141])]
        # Only frames actually recovered by the background solver get the
        # new flag. The caller must supply original source-frame offsets.
        with patch('flowhmr.multishot.background_camera.continue_background_run',
                   return_value=(camera, evidence)) as solve:
            for labels in (['failed'], ['no_observation']):
                report['shots'][0]['labels'] = labels
                _, rows = recover_entry_exit('clip', camera, args['rt'], None, args['valid'], args['valid'],
                                             report, lambda: None)
                if labels == ['failed']:
                    self.assertFalse(rows)
                    solve.assert_not_called()
            solve.assert_called_once()
            np.testing.assert_array_equal(solve.call_args.args[4], ~visible)
        report['background_alignment'] = rows
        mask = np.array(source_body_visibility(camera, report))
        np.testing.assert_array_equal(np.flatnonzero(~mask), np.arange(5,21))

    def test_additional_runs_use_the_same_camera_and_keep_unverified_gaps(self):
        args = fixed_tracks(120, 60)
        rt, points, usable = args['rt'], args['points'], args['observation_support']
        x = np.linspace(-.1, .1, len(rt))
        rt[:,0,3] = x
        points[:,:,0] += x[:,None]
        # Interrupt the second run with a conflicting pose. The last
        # fourteen frames alone cannot support another camera range.
        args['joints'][158:-14,:,0] += 2.
        runs = recover_supported_run(rt, args['K'], args['joints'], points, usable,
                                     args['image_size_hw'], [0,-1,0], 1.,
                                     check=lambda: None, ground_min=None)
        self.assertEqual(len(runs), 2)
        np.testing.assert_array_equal(runs[0][0], np.arange(120))
        np.testing.assert_array_equal(runs[1][0], np.arange(132,158))
        np.testing.assert_allclose(runs[0][1][-1,:3,:3], runs[1][1][0,:3,:3])
        self.assertAlmostEqual(runs[1][1][0,0,3]-runs[0][1][-1,0,3], x[132]-x[119], places=4)
        self.assertEqual(runs[1][2]['training_frames'], runs[0][2]['training_frames'])

    def test_cropped_failure_explains_missing_body_evidence(self):
        args = fixed_tracks(50,50)
        args['joints'][-50:,:,0] += 1.6
        args['points'][:, MH[:2], 1] = -5.
        with self.assertRaisesRegex(ValueError, '肩部和骨盆'):
            recover_camera(**args)

    def test_vmd_gap_emits_neither_camera_keys_nor_false_gimbal_warnings(self):
        args = fixed_tracks(50,50)
        rt = args['rt']
        rt[:,:3,:3] = np.diag([1.,-1.,-1.])
        rt[:,2,3] = 4.
        valid = args['observation_support']
        cam = Camera(rt, args['K'], valid, np.zeros(len(rt), int), np.array([480,640]), 120)
        with TemporaryDirectory() as folder, warnings.catch_warnings():
            warnings.filterwarnings('error', message='Gimbal lock.*')
            path = Path(folder)/'camera.vmd'
            export_camera_vmd(cam, args['joints'], path)
            raw = path.read_bytes()
            self.assertEqual(len(raw), 62+100*KEY.size+12)
            frames = [KEY.unpack_from(raw, 62+i*KEY.size)[0] for i in range(100)]
            np.testing.assert_array_equal(frames, np.flatnonzero(valid)+120)
