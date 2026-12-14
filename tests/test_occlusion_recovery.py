import unittest
from unittest.mock import Mock, patch

import numpy as np

from flowhmr.utils import track_recovery as recovery
from test_track_recovery import result, track


class OcclusionRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.read = patch('flowhmr.utils.runtime_video_processing.open_video_at_frame').start()
        self.model = patch('flowhmr.utils.track_appearance.AppearanceExtractor').start().return_value
        self.addCleanup(patch.stopall)
        self.image = np.random.default_rng(55).integers(0, 255, (128, 128, 3), dtype=np.uint8)
        self.hidden = self.image.copy()
        self.hidden[10:116, 32:96] = 125
        self.one = np.array([1., 0.])
        self.other = np.array([0., 1.])
        self.model.face.return_value = None
        self.model.body.return_value = self.one

    def recover(self, gap=None, after=None):
        if gap is None:
            gap = self.hidden
        if after is None:
            after = self.image
        def open_at(_, start, check):
            cap = Mock()
            cap.read.side_effect = [(True, self.image if t < 54 else gap if t < 66 else after)
                                    for t in range(start, 91)]
            return cap
        self.read.side_effect = open_at
        data = result(track(2, 66, 91), track(1, 30, 54))
        detector = Mock()
        detector.run_human_detection.return_value = None
        recovery.recover_tracks(data, 'video', detector, lambda: None)
        return data.tracks

    def test_missing_interval_stays_unobserved_and_separate_for_motion(self):
        merged, = self.recover()
        self.assertEqual(merged.bytetrack_ids, (1, 2))
        np.testing.assert_array_equal(merged.frames, np.r_[30:54, 66:91])
        self.assertEqual([p.length for p in merged.source_fragments], [24, 25])
        self.assertEqual(merged.length, 49)

    def test_blank_full_image_scene_change_and_visible_gap_do_not_join(self):
        self.assertEqual(len(self.recover(gap=np.zeros_like(self.image))), 2)
        self.assertEqual(len(self.recover(after=255-self.image)), 2)
        self.assertEqual(len(self.recover(gap=self.image)), 2)
        self.model.body.assert_not_called()

    def test_similar_background_or_same_clothing_cannot_override_identity(self):
        self.model.body.side_effect = [self.one]*21 + [self.other]*7
        self.assertEqual(len(self.recover()), 2)
        self.model.body.side_effect = None
        self.model.face.side_effect = [self.one]*7 + [self.other]*7
        self.assertEqual(len(self.recover()), 2)

    def test_unavailable_or_damaged_identity_descriptor_is_not_a_match(self):
        for feature in (None, np.array([np.nan, 0.])):
            self.model.body.return_value = feature
            self.assertEqual(len(self.recover()), 2)
            self.assertFalse(recovery._consistent_appearance([None]*8, [4], lambda: None,
                                                               alternating=True))

    def test_abrupt_turn_requires_pooled_agreement_on_both_sides(self):
        angles = np.deg2rad([0]*5 + [-30, -30, 30, 30] + [0]*5)
        features = np.stack([np.cos(angles), np.sin(angles)], axis=1)
        def accepted(alternating):
            self.model.body.side_effect = list(features)
            return recovery._consistent_appearance([None]*14, [7], lambda: None,
                                                    alternating=alternating)
        self.assertFalse(accepted(False))
        self.assertTrue(accepted(True))
        features[-1] = self.other
        self.assertFalse(accepted(True))

    def test_cancel_closes_the_recheck(self):
        check = Mock(side_effect=[None, None, InterruptedError()])
        self.read.return_value.read.return_value = True, self.image
        with self.assertRaises(InterruptedError):
            recovery._occluded_identity('video', track(1, 30, 54), track(2, 66, 91), check)
        self.read.return_value.release.assert_called_once()
