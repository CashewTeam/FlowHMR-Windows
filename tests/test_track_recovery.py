import unittest
from unittest.mock import Mock, patch

import numpy as np

from flowhmr.utils import track_recovery as recovery
from flowhmr.utils.runtime_video_processing import TrackInfo, TrackingResult, VideoProcessor


def track(i, a, b):
    return TrackInfo(i, np.arange(a,b), np.tile(np.array([32,10,96,116], dtype='f'), (b-a,1)), b-a)


def result(*tracks):
    return TrackingResult(list(tracks), 200, 128, 128, (30,90), ((30,91),))


class TrackRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.read = patch('flowhmr.utils.runtime_video_processing.open_video_at_frame').start()
        self.addCleanup(patch.stopall)
        self.image = np.random.default_rng(124).integers(0,255,(128,128,3), dtype=np.uint8)
        self.cap = self.read.return_value
        self.cap.read.return_value = True, self.image
        self.detector = Mock()
        self.box = np.array([[32,10,96,116,.9]], dtype='f')
        self.detector.run_human_detection.return_value = self.box

    def recover(self, data, check=lambda: None):
        recovery.recover_tracks(data, 'clip', self.detector, check)
        return data.tracks

    def test_gap_including_confirmation_frame_is_fully_measured(self):
        a, b = track(1,30,54), track(3,66,91)
        data = result(b,a)
        merged, = self.recover(data)
        self.assertEqual(merged.bytetrack_ids, (1,3))
        self.assertEqual(self.detector.run_human_detection.call_count, 12)
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.args[1], 53)
        self.cap.release.assert_called_once()
        np.testing.assert_array_equal(merged.frames, np.arange(30,91))
        self.assertFalse(merged.source_fragments)
        self.assertEqual(a.length,24)
        boxes, bounds = VideoProcessor.track_bboxes(data,0)
        self.assertEqual(boxes.shape,(61,4))
        np.testing.assert_array_equal(bounds,[30,90])

    def test_missing_or_ambiguous_detection_never_becomes_evidence(self):
        for bad in [None, np.repeat(self.box, 2, axis=0), self.box*np.nan, self.box+[80,0,80,0,0]]:
            self.detector.run_human_detection.side_effect = [self.box,bad]
            data = result(track(1,30,54), track(2,66,91))
            self.assertEqual(len(self.recover(data)),2)
            self.assertEqual(data.tracks[0].length,24)

    def test_cuts_overlaps_other_people_sam2_and_long_absences_are_not_bridged(self):
        a, b = track(1,30,54), track(2,66,91)
        cut = result(a,b)
        cut.shots = ((30,60),(60,91))
        known = track(2,66,91)
        known.sam2_object_ids = (5,)
        for data in [cut, result(a,track(2,53,91)), result(a,b,track(3,51,55)),
                     result(a,known), result(a,track(2,75,91))]:
            n = len(data.tracks)
            self.assertEqual(len(self.recover(data)),n)
        self.read.assert_not_called()

    def test_internal_gap_and_chained_ids_preserve_unique_order(self):
        a = track(1,30,50)
        a.frames[10:] += 3
        data = result(a, track(2,55,70), track(7,74,91))
        merged, = self.recover(data)
        self.assertEqual(merged.bytetrack_ids,(1,2,7))
        np.testing.assert_array_equal(merged.frames,np.arange(30,91))
        self.assertEqual(merged.length,len(merged.bboxes))

    def alternating(self):
        a, b = track(1,30,57), track(3,57,91)
        # ID 3 briefly appears at 53, ID 1 returns at 54, then 3 takes over.
        a.frames = np.delete(a.frames, 23)
        a.bboxes = np.delete(a.bboxes, 23, axis=0)
        a.length = len(a.frames)
        b.frames[0] = 53
        return a, b

    def test_alternating_ids_retain_only_measured_frames(self):
        a, b = self.alternating()
        with patch.object(recovery, '_consistent_appearance', return_value=True):
            joined, = self.recover(result(b, a))
        self.assertEqual(joined.bytetrack_ids, (1, 3))
        np.testing.assert_array_equal(joined.frames, np.delete(np.arange(30,91), 27))
        self.assertEqual(joined.length, len(joined.bboxes))
        self.detector.run_human_detection.assert_not_called()
        self.cap.release.assert_called_once()

    def test_alternation_rejects_conflicts_before_reading_video(self):
        a, b = self.alternating()
        different = self.alternating()[1]
        different.bboxes[:, [0,2]] += 48
        simultaneous = self.alternating()[1]
        simultaneous.frames[0] = 54
        cut = result(a,b)
        cut.shots = ((30,54),(54,91))
        assigned = self.alternating()[1]
        assigned.sam2_object_ids = (7,)
        for data in (result(a,different), result(a,simultaneous), cut,
                     result(a,b,track(4,53,55)), result(a,assigned)):
            n = len(data.tracks)
            self.assertEqual(len(self.recover(data)), n)
        self.read.assert_not_called()

    def test_alternation_rejects_changed_identity_and_missing_evidence(self):
        with patch.object(recovery, '_consistent_appearance', return_value=False) as appearance:
            self.assertEqual(len(self.recover(result(*self.alternating()))), 2)
            appearance.assert_called_once()
        self.cap.read.return_value = False, None
        self.assertEqual(len(self.recover(result(*self.alternating()))), 2)
        self.cap.read.return_value = True, np.zeros_like(self.image)
        self.assertEqual(len(self.recover(result(*self.alternating()))), 2)
        self.assertEqual(self.cap.release.call_count, 3)

    def test_alternation_cancellation_preserves_both_tracks(self):
        data = result(*self.alternating())
        check = Mock(side_effect=[None, None, InterruptedError()])
        with self.assertRaises(InterruptedError):
            self.recover(data, check)
        self.assertEqual(len(data.tracks), 2)
        self.cap.release.assert_called_once()

    def test_weak_flow_requires_appearance_agreement_across_each_step(self):
        with patch.object(recovery, '_step', return_value=False), patch(
                'flowhmr.utils.track_appearance.AppearanceExtractor') as extractor:
            a, b = np.eye(2)
            for features, expected in [([a,a,b,a,a],2),([a]*5,1),([a,a,a,b,b],2)]:
                extractor.return_value.body.side_effect = features
                data = result(track(1,30,54), track(2,57,91))
                self.assertEqual(len(self.recover(data)),expected)

    def test_blank_or_cut_in_video_rejects_cached_join(self):
        for image in [np.zeros_like(self.image), self.image//3]:
            self.cap.read.side_effect = [(True,self.image)]*2+[(True,image)]*3
            with patch.object(recovery, '_step', return_value=True):
                self.assertEqual(len(self.recover(result(track(1,30,54), track(2,57,91)))),2)

    def test_cancel_does_not_publish_partial_tracks(self):
        check = Mock(side_effect=[None,None,None,None,InterruptedError()])
        data = result(track(1,30,54), track(2,66,91))
        with self.assertRaises(InterruptedError):
            self.recover(data,check)
        self.assertEqual(len(data.tracks),2)
        self.cap.release.assert_called_once()
