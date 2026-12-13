"""Regression tests for restarting a partially completed queue."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from src.downloads.session_view import initialize_download_progress


class RestoredProgressTests(unittest.TestCase):
    def test_original_total_and_remaining_work(self):
        app = SimpleNamespace(_batch={"status": "active", "urls": ["a", "b", "c"]},
                              total_files=Mock(), completed_files=Mock(), studio_queue_parent=True)
        pending, total = initialize_download_progress(app, ["c"], [], resume_urls=["c"], retry_audio_url=None)
        self.assertEqual((pending, total), (["c"], 3))
        app.completed_files.reset.assert_called_once_with(2)
        app.total_files.reset.assert_called_once_with(3)
        self.assertEqual(app._resume_completed_urls, ["a", "b"])
        ledger = app._dashboard_session.telemetry
        ledger.configure(total, False, False)
        ledger.start_download(total, restored_urls=app._resume_completed_urls)
        self.assertEqual(ledger.stages["download"]["done"], 2)
        ledger.download_done("video", "a")
        self.assertEqual(ledger.stages["download"]["done"], 2)
        ledger.download_done("video", "c")
        self.assertEqual(ledger.stages["download"]["done"], 3)

    def test_audio_only_does_not_count_pending_downloads_as_completed(self):
        app = SimpleNamespace(_batch={"status": "audio_pending", "urls": ["a", "b"]},
                              total_files=Mock(), completed_files=Mock())
        pending, total = initialize_download_progress(app, [], [], resume_urls=[], retry_audio_url=None)
        self.assertEqual((pending, total), ([], 0))
        app.completed_files.reset.assert_called_once_with(0)


if __name__ == "__main__":
    unittest.main()
