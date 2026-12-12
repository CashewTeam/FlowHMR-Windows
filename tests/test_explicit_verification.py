import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flowhmr import model_files, model_integrity, model_sources


class ExplicitVerificationTest(unittest.TestCase):
    def test_same_fingerprint_replacement_is_rehashed_in_both_directions(self):
        valid, damaged = b'weights-A', b'weights-B'
        name = model_files.FLOWHMR_CKPT
        asset = model_sources.Asset(name, len(valid), hashlib.sha256(valid).hexdigest())
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / name
            path.parent.mkdir()
            path.write_bytes(valid)
            fingerprint = model_integrity._fingerprint(path.stat())
            with (patch.object(model_files, 'MODEL_ROOT', root),
                  patch.object(model_integrity, '_assets', {name: asset}),
                  patch.object(model_integrity, '_CACHE_PATH', root/'cache.json'),
                  patch.object(model_integrity, '_cache', None),
                  patch.object(model_integrity, '_cache_stamp', None),
                  patch.object(model_integrity, '_fingerprint', return_value=fingerprint)):
                def verify():
                    return model_integrity.verify(deep=True, required_paths=[path])[0]

                self.assertTrue(verify().ok)
                path.write_bytes(damaged)
                self.assertEqual(verify().detail_code, 'file_digest_mismatch')
                self.assertFalse(model_integrity.check(path).ok)
                path.write_bytes(valid)
                self.assertTrue(verify().ok)
                # Routine polls can still read the refreshed cache without opening the weights.
                with patch.object(Path, 'open', side_effect=AssertionError('unexpected read')):
                    self.assertTrue(model_integrity.check(path).ok)
                    self.assertEqual(model_integrity.digest(path), asset.sha256)
