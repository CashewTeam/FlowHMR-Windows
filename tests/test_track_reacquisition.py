import unittest
from unittest.mock import patch

import numpy as np

from flowhmr.utils.track_fragments import propose_short_gap


def person(start, end, track, x=20):
    return dict(track_id=track, start=start, end=end, frames=list(range(start,end+1)),
                boxes=[[x, 8, x+40, 100]]*(end-start+1))


class ReacquisitionTest(unittest.TestCase):
    def test_short_loss_preserves_observations_and_checks_identity_evidence(self):
        class Video:
            def set(self, prop, index):
                self.index = int(index)
                return True

            def read(self):
                color = 80 if self.index < 30 else after
                image = np.full((110,140,3), color, np.uint8)
                image[50:] = color + 40
                if self.index >= 30 and reverse:
                    image[28:72] = image[28:72][::-1].copy()
                return True, image

            def release(self):
                pass

        with patch('cv2.VideoCapture', return_value=Video()):
            tracks = [person(34,58,2), person(2,28,1)]
            reverse = False
            after = 80
            joined = propose_short_gap('clip', tracks, (0,59), lambda: None)
            self.assertEqual(joined['observed_frames'], list(range(2,29))+list(range(34,59)))
            self.assertEqual(joined['frames'][0], 0)
            self.assertEqual(joined['frames'][-1], 59)
            after = 200
            self.assertIsNone(propose_short_gap('clip', tracks, (0,59), lambda: None))
            # Same palette, opposite colour layout at the handoff.
            after, reverse = 80, True
            self.assertIsNone(propose_short_gap('clip', tracks, (0,59), lambda: None))

    def test_ambiguous_or_distant_tracks_do_not_trigger_a_suggestion(self):
        for pair in [
            [person(0,30,1), person(25,59,2)],
            [person(0,20,1), person(32,59,2)],
            [person(0,25,1), person(28,59,2,70)],
            [dict(person(0,25,1), sam2_object_ids=[4]), dict(person(28,59,2), sam2_object_ids=[7])],
            [person(0,25,1), person(28,59,2), person(30,59,3)],
        ]:
            with patch('cv2.VideoCapture', side_effect=AssertionError('ambiguous input')):
                self.assertIsNone(propose_short_gap('clip', pair, (0,59), lambda: None))
