import json
import unittest

from flowhmr.character_library import _pose


class PmxPoseVersionTest(unittest.TestCase):
    def test_thumb_version_survives_save_and_reload(self):
        for version in [1, 2]:
            pose = _pose(dict(pmxBaselineVersion=version, boneOffsets={
                'rotations': {'35': [1, 2, 3]}, 'translations': {'50': [.1, 0, 0]}}))
            self.assertEqual(pose['pmxBaselineVersion'], version)
            self.assertEqual(pose['boneOffsets']['rotations']['35'], [1, 2, 3])
            self.assertEqual(_pose(json.loads(json.dumps(pose))), pose)

    def test_vrm_version_is_independent(self):
        self.assertNotIn('vrmBaselineVersion', _pose(dict(vrmBaselineVersion=2)))
        self.assertNotIn('pmxBaselineVersion', _pose(dict(pmxBaselineVersion=True)))
        self.assertNotIn('pmxBaselineVersion', _pose(dict(pmxBaselineVersion=3)))
