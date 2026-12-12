import unittest

from flowhmr.utils.runtime_hamer import _worker_failure


class HamerDiagnosticsTest(unittest.TestCase):
    def test_warning_without_traceback_shows_exit_code_and_log_path(self):
        warning = ["layers.py:49: FutureWarning: Importing from timm.models.layers is deprecated",
                   "  warnings.warn(message, FutureWarning)"]
        for tail in (warning, []):
            message = _worker_failure(0xC0000005, tail)
            self.assertIn("0xC0000005", message)
            self.assertIn("logs/web.stdout.log", message)
            self.assertNotIn("Warning", message)

    def test_exception_survives_trailing_warnings(self):
        cause = "torch.cuda.OutOfMemoryError: CUDA out of memory"
        message = _worker_failure(1, [cause, "file.py:1: UserWarning: cleanup", ""])
        self.assertIn(cause, message)
        self.assertNotIn("UserWarning", message)
