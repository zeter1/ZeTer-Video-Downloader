"""Regression tests for terminal errors, useful resume progress and deferred retries."""
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace

from src.core.concurrency import ThreadSafeList
from src.core.download_temp import download_workspace_sizes, download_workspace_progress
from src.core.subprocess_runner import _is_ytdlp_diagnostic_landmark
from src.downloads.youtube_failure_diagnostics import analyze_yt_dlp_failure
from src.downloads.youtube_failure_reporting import report_failed_attempt
from src.downloads.youtube_queue_policy import RetryBudget, queue_capabilities, retry_deferred_downloads
from src.downloads.youtube_retry import failure_message_evidence
from tests.test_youtube_queue_policy import SyntheticApp
from tests.support.problem_diagnostics_fixture import make_diagnostic_app


class NetworkRecoveryTests(unittest.TestCase):
    def test_terminal_error_survives_traceback_and_debug_flags(self):
        for message in (
            "HTTP Error 503: Service Unavailable",
            "ConnectionResetError(10054, remote host closed connection)",
            "2445293 bytes read, 1550795 more expected",
        ):
            with self.subTest(message=message):
                error = "[download] Got error: " + message + ". Giving up after 3 retries"
                output = "[debug] --no-cookies-from-browser --socket-timeout 30\nERROR:\n" + error
                output += "\nTraceback (most recent call last):\n" + "  self.trouble('ERROR:', message)\n" * 150
                self.assertIn(message.casefold(), failure_message_evidence(output))
                self.assertTrue(_is_ytdlp_diagnostic_landmark(error))
                self.assertEqual(analyze_yt_dlp_failure(output)["kind"], "network_or_access_failure")
                app = SyntheticApp()
                result = subprocess.CompletedProcess([], 1, output[-3000:], "")
                result.diagnostic_landmarks = [error]
                failure = report_failed_attempt(
                    app, url="fixture", attempt=1, strategy={"name": "test"}, command=[],
                    result=result, elapsed_sec=150, socket_timeout=30, proxy_enabled=False,
                    proxy_url_masked="", network_failure_count=0, slow_network_failure_count=0,
                    attempt_summaries=[], strategy_count=2, download_temp_dir="fixture",
                    expected_video_id="id", progressed=True)
                self.assertTrue(failure.is_network_error)
                self.assertEqual(failure.network_failure_count, 0)
                self.assertIn(message.casefold(), failure.last_error)

    def test_retry_budget_counts_stalled_network_separately_and_is_bounded(self):
        budget = RetryBudget()
        for _ in range(4):
            budget.failed(160, network=True, progressed=True)
        self.assertFalse(budget.exhausted())
        self.assertEqual(budget.network_stalled_sec, 0)
        budget.failed(650, network=True)
        self.assertFalse(budget.exhausted())
        budget.failed(600, network=True)
        self.assertTrue(budget.exhausted())
        budget = RetryBudget()
        for _ in range(12):
            budget.failed(150, network=True, progressed=True)
        self.assertTrue(budget.exhausted())

    def test_workspace_measures_media_not_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            part = root / "video.f137.mp4.part"
            part.write_bytes(b"abc")
            before = download_workspace_sizes(root)
            (root / "video.ytdl").write_bytes(b"metadata")
            self.assertFalse(download_workspace_progress(before, download_workspace_sizes(root)))
            part.write_bytes(b"abcdef")
            self.assertTrue(download_workspace_progress(before, download_workspace_sizes(root)))

    def test_deferred_pass_only_transient_once_and_does_not_count_progress(self):
        app = SyntheticApp()
        app.download_single_video_task = Mock()
        failed, videos, problems = ThreadSafeList(), ThreadSafeList(), ThreadSafeList()
        for url in ("transient", "permanent", "still-failing"):
            failed.append(url)
        for url in ("transient", "still-failing"):
            queue_capabilities(app).note_transient_failure(url)
        def worker(url, index, out, errors, problematic, *, count_progress):
            self.assertFalse(count_progress)
            if url == "transient":
                out.append("recovered.mp4")
            else:
                errors.append(url)
        app.download_single_video_task.side_effect = worker
        retry_deferred_downloads(app, ["transient", "permanent", "still-failing"], videos, failed, problems)
        self.assertEqual(videos.copy(), ["recovered.mp4"])
        self.assertEqual(failed.copy(), ["permanent", "still-failing"])
        self.assertEqual(app.download_single_video_task.call_count, 2)
        app.cancel_flag.set()
        retry_deferred_downloads(app, ["transient", "permanent", "still-failing"], videos, failed, problems)
        self.assertEqual(app.download_single_video_task.call_count, 2)

    def test_deferred_cannot_be_submitted_twice(self):
        app = SyntheticApp()
        app.download_single_video_task = Mock()
        failed, videos, problems = ThreadSafeList(), ThreadSafeList(), ThreadSafeList()
        failed.append("transient")
        queue_capabilities(app).note_transient_failure("transient")
        for _ in range(2):
            retry_deferred_downloads(app, ["transient"], videos, failed, problems)
        self.assertEqual(app.download_single_video_task.call_count, 1)
        self.assertEqual(failed.copy(), ["transient"])

    def test_diagnostics_localized_auth(self):
        with tempfile.TemporaryDirectory() as d:
            app = make_diagnostic_app(Path(d))
            output = "ERROR: [youtube] fixture: Войдите в аккаунт, чтобы подтвердить, что вы не бот."
            hint = app._ai_debug_hint_for_problem_log("yt_dlp_download_attempt", "failure", output, None)
            self.assertEqual(hint["category"], "auth_or_cookies")
            self.assertEqual(hint["error_code"], "youtube_auth_required")

    def test_diagnostics_do_not_treat_cookie_flag_as_auth_failure(self):
        with tempfile.TemporaryDirectory() as d:
            app = make_diagnostic_app(Path(d))
            output = "[debug] --no-cookies-from-browser --socket-timeout 30\nERROR:\n[download] Got error: HTTP Error 503: Service Unavailable\n  self.trouble('ERROR:', message)"
            hint = app._ai_debug_hint_for_problem_log("yt_dlp_download_attempt", "failure", "", None, output)
            self.assertEqual(hint["category"], "network_or_tls")
            self.assertEqual(hint["error_code"], "network_http_transient")
            hint = app._ai_debug_hint_for_problem_log("yt_dlp_download_attempt", "failure", "", None,
                                                    "[debug] --no-cookies-from-browser\nERROR: unknown failure")
            self.assertEqual(hint["category"], "unknown")


if __name__ == "__main__":
    unittest.main()
