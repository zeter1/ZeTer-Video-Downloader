"""Queue tests with controlled completion order. No GUI, network or live state."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from src.application import VideoDownloader
from src.core.concurrency import ThreadSafeList
from src.core.session_settings import output_mode
from src.downloads.pipeline import process_queue
from src.downloads.queue_state import validate_batch, read_batch
from src.downloads.session_view import DownloadSessionView
from src.downloads.youtube_queue_policy import queue_capabilities, transfer_growth, RetryBudget
from src.downloads.youtube_command import build_ytdlp_download_command
from tests.support.problem_diagnostics_fixture import make_diagnostic_app


class AcceleratedQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="очередь тест ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.urls = ["https://example.invalid/" + str(i) for i in range(3)]
        app = self.app = VideoDownloader.__new__(VideoDownloader)
        app.settings = {"audio_quality": "192k", "skip_downloaded": False, "merge_audio": False,
                        "save_path": str(self.root), "download_subtitles": True}
        app.max_concurrent = 2
        app.cancel_flag = threading.Event()
        app._batch_lock = threading.Lock()
        app.file_lock = threading.Lock()
        app.started_queues_dir = self.root / "queues"
        app.download_threads = []
        app.download_start_time = 0
        app.downloaded_url_hashes = set()
        app.downloaded_video_ids = set()
        app._dashboard_session = DownloadSessionView(self.urls)
        app._dashboard_session.telemetry.configure(3, False, False)
        app._dashboard_session.telemetry.start_download(3)
        for name in ("log", "file_logger", "record_problem", "update_progress", "merge_audio_files",
                     "finish_download", "save_failed_downloads_session", "write_problem_session_summary"):
            setattr(app, name, Mock())
        self.shared = [ThreadSafeList() for _ in range(3)]

    def test_mp3_starts_before_other_transfer_ends_and_deferred_rejoins_in_url_order(self):
        app = self.app
        encoded = []
        first_encoded = threading.Event()
        second_ready = threading.Event()
        def worker(url, index, videos, failed, problems, *, count_progress=True):
            if index == 0:
                if not first_encoded.wait(3):
                    raise AssertionError("Encoder did not start during transfers")
            if index == 2 and count_progress:
                queue_capabilities(app).note_transient_failure(url)
                failed.append(url)
                return
            path = str(self.root / f"{index}.mp4")
            videos.append(path)
            app._dashboard_session.update(url, "video", path)
            if index == 1:
                second_ready.set()
            return path

        def encode(paths, destination, **kwargs):
            self.assertTrue(second_ready.is_set())
            self.assertTrue(kwargs["streaming"])
            self.assertEqual(len(paths), 1)
            path = Path(paths[0])
            encoded.append((path.stem, threading.get_ident()))
            app._dashboard_session.audio(path, "done", path.with_suffix(".mp3"))
            first_encoded.set()
            return [path.stem + ".mp3"]

        app.download_single_video_task = worker
        app.convert_videos_to_audio = encode
        _, sources, outputs = process_queue(app, self.urls, self.shared, self.root)
        self.assertEqual([Path(p).stem for p in sources], ["0", "1", "2"])
        self.assertEqual(outputs, ["0.mp3", "1.mp3", "2.mp3"])
        self.assertEqual(encoded[0][0], "1")
        self.assertEqual(len(set(thread for _, thread in encoded)), 1)
        self.assertEqual(self.shared[1].copy(), [])
        self.assertEqual([row[0] for _, row in app._dashboard_session.snapshot()[1]], ["done"] * 3)
        self.assertEqual(app._dashboard_session.telemetry.snapshot()["stages"][1][2:6], ("done", 3, 3, 0))

    def test_cancel_during_encode_does_not_start_pending_jobs_or_merge(self):
        app = self.app
        app.max_concurrent = 1
        app.settings["merge_audio"] = True
        started = threading.Event()
        def download(url, index, videos, failed, problems):
            if index:
                self.assertTrue(started.wait(2))
            videos.append(str(index) + ".mp4")
            return str(index) + ".mp4"
        def encode(*args, **kwargs):
            app.cancel_flag.set()
            started.set()
            return []
        app.download_single_video_task = download
        app.convert_videos_to_audio = Mock(side_effect=encode)
        app.download_manager(self.urls)
        self.assertEqual(app.download_outcome, "cancelled")
        app.convert_videos_to_audio.assert_called_once()
        app.merge_audio_files.assert_not_called()
        app.finish_download.assert_called_once()

    def test_cancel_keeps_count_of_previously_published_mp3(self):
        app = self.app
        app.max_concurrent = 1
        app.settings["merge_audio"] = True
        converted = threading.Event()
        def worker(url, index, videos, *args):
            if index:
                if not converted.wait(3):
                    raise AssertionError("Encoder did not finish")
                app.cancel_flag.set()
                return
            videos.append("first.mp4")
            return "first.mp4"
        def encode(*args, **kwargs):
            converted.set()
            return ["first.mp3"]
        app.download_single_video_task = worker
        app.convert_videos_to_audio = encode
        app.download_manager(self.urls)
        self.assertEqual(app.download_outcome, "cancelled")
        self.assertEqual(app.write_problem_session_summary.call_args.args[1]["converted_audio_count"], 1)
        app.merge_audio_files.assert_not_called()

    def test_failed_legacy_batch_reopens_as_both_only_for_missing_url_through_real_worker(self):
        from src.core.concurrency import SafeCounter
        app = self.app
        links = ["https://vimeo.com/1234", "https://vimeo.com/5678"]
        video_dir, audio_dir = self.root / "Видео", self.root / "Аудио"
        video_dir.mkdir()
        audio_dir.mkdir()
        video = video_dir / "saved.mp4"
        audio = audio_dir / "saved.mp3"
        video.write_bytes(b"verified video")
        audio.write_bytes(b"verified audio")
        app.begin_download_batch(links, links, str(self.root), datetime.now().astimezone(),
                                 audio_options={"audio_quality": "128k", "merge_audio": True, "split_hours": 10})
        app.prepare_media_receipt("video_files", links[1], video, video)
        app.prepare_media_receipt("audio_files", video.name, audio, audio)
        app._change_active_batch(url=links[1], status="failed")
        old = read_batch(app._batch_path)
        old.pop("output_mode")
        app._atomic_write_json_file(app._batch_path, old)
        app.settings.update(output_mode="video", skip_downloaded=True, proxy_enabled=False, proxy_url="", split_hours=0)
        app.is_downloading = app._closing_download_window = False
        app._draft_on_disk = "\n".join(links)
        app.missing_deps = []
        app.youtube_strategy_state_lock = threading.Lock()
        app.studio_queue_parent = object()
        app.main_progress = {}
        app.total_files, app.completed_files = SafeCounter(), SafeCounter()
        app.is_url_downloaded = Mock(return_value=True)
        app.save_queue_draft = Mock(return_value=True)
        app.get_proxy_url = Mock(return_value="")
        for name in ("concurrent_var", "download_btn", "cancel_btn", "main_progress_frame", "save_path",
                     "set_save_path_controls_enabled", "update_main_progress", "save_current_settings"):
            setattr(app, name, Mock())
        app.concurrent_var.get.return_value = 2
        app.save_path.get.return_value = str(self.root)
        invoked = []
        def worker(url, index, videos, *args):
            invoked.append(url)
            target = video_dir / "new.mp4"
            target.write_bytes(b"new")
            app.prepare_media_receipt("video_files", url, target, target)
            app._change_active_batch(url=url)
            app._dashboard_session.update(url, "video", str(target))
            videos.append(str(target))
            return str(target)
        app.download_single_video_task = worker
        app.convert_videos_to_audio = Mock(return_value=[str(audio_dir / "new.mp3")])
        app.resume_paused_download()
        app._download_manager_thread.join(5)
        self.assertFalse(app._download_manager_thread.is_alive())
        self.assertEqual(app.download_outcome, "completed", app.record_problem.call_args_list)
        self.assertEqual(invoked, [links[0]])
        self.assertEqual(app.download_settings_snapshot["output_mode"], "both")
        self.assertEqual(app.download_settings_snapshot["audio_quality"], "128k")
        self.assertEqual(app.settings["output_mode"], "video")
        self.assertEqual(app.convert_videos_to_audio.call_count, 1)
        self.assertEqual(app.merge_audio_files.call_args.args[0], [str(audio_dir / "new.mp3"), str(audio)])
        self.assertEqual(read_batch(app._batch_path)["status"], "completed")
        self.assertEqual(audio.read_bytes(), b"verified audio")

    def test_audio_temporary_track_is_not_presented_as_published_video(self):
        view = DownloadSessionView(self.urls)
        view.telemetry.configure(3, False, False, mode="audio")
        for url, status in zip(self.urls, ("audio_error", "cancelled", "audio_missing")):
            path = self.root / (url[-1] + ".webm")
            view.update(url, "audio_source", path)
            view.audio(path, status)
            self.assertEqual(view.media_paths(url), (None, None))
        view.finish("cancelled")
        self.assertEqual(view.result()[0], 0)
        restored = DownloadSessionView([], self.urls)
        restored.ready_mp3(self.urls[0], self.root / "ready.mp3")
        restored.finish("completed")
        self.assertEqual(restored.result(), (1, 0))

    def test_video_only_never_converts_or_merges(self):
        app = self.app
        app.settings.update(output_mode="video", merge_audio=True)
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        app._dashboard_session.telemetry.configure(3, True, True, mode="video")
        def worker(url, index, videos, *args):
            path = f"{index}.mp4"
            videos.append(path)
            return path
        app.download_single_video_task = worker
        app.convert_videos_to_audio = Mock()
        app.download_manager(self.urls)
        app.convert_videos_to_audio.assert_not_called()
        app.merge_audio_files.assert_not_called()
        self.assertFalse((self.root / "Аудио").exists())
        self.assertEqual(app.download_outcome, "completed")
        self.assertEqual([r[0] for r in app._dashboard_session.telemetry.snapshot()["stages"]], ["download"])
        self.assertEqual(read_batch(app._batch_path)["output_mode"], "video")

    def test_output_mode_survives_reload_old_queue_defaults_to_both_and_worker_uses_snapshot(self):
        app = self.app
        app.settings_file = self.root / "settings.json"
        for mode in ("audio", "video", "both", "audio"):
            app.settings["output_mode"] = mode
            app.save_settings()
            fresh = VideoDownloader.__new__(VideoDownloader)
            fresh.settings_file = app.settings_file
            fresh.load_settings()
            self.assertEqual(output_mode(fresh), mode)
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        old = read_batch(app._batch_path)
        self.assertEqual(old.pop("output_mode"), "audio")
        validate_batch(old)
        self.assertEqual(old.get("output_mode", "both"), "both")
        with self.assertRaises(ValueError):
            validate_batch(dict(old, output_mode=[]))
        app.download_settings_snapshot = {"output_mode": "video"}
        observed = []
        thread = threading.Thread(target=lambda: observed.append(output_mode(app)))
        thread.start()
        thread.join(timeout=3)
        self.assertEqual(observed, ["video"])
        self.assertEqual(output_mode(app), "audio")

    def test_audio_receipt_is_independent_of_mp4_history_and_checked_after_restart(self):
        app = self.app
        app.settings.update(output_mode="audio", skip_downloaded=True)
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        url = self.urls[1]
        app.remember_downloaded_url_in_memory(url)
        self.assertFalse(app.should_skip_downloaded(url))
        target = self.root / "Аудио" / "трек.mp3"
        target.parent.mkdir()
        target.write_bytes(b"mp3")
        app.prepare_media_receipt("audio_only_files", url, target, target)
        batch = read_batch(app._batch_path)
        self.assertEqual(app._unfinished_batch_urls(batch), self.urls[::2])
        app.remember_mode_result(self.urls[0], "audio")
        self.assertTrue(app.should_skip_downloaded(self.urls[0]))
        app.settings["output_mode"] = "both"
        self.assertFalse(app.should_skip_downloaded(self.urls[0]))
        target.write_bytes(b"replacement")
        self.assertEqual(app._unfinished_batch_urls(batch), self.urls)

    def test_unpublished_receipts_never_hide_a_new_download(self):
        from src.downloads.queue_state import STARTED_QUEUES_FOLDER
        app = self.app
        app.download_archive_dir = self.root
        app.started_queues_dir = self.root / STARTED_QUEUES_FOLDER
        app.history_dir = self.root / "history"
        app.downloaded_sessions_dir = self.root / "machine"
        app.settings.update(skip_downloaded=True, output_mode="audio")
        audio_dir = self.root / "Аудио"
        audio_dir.mkdir()
        staged = audio_dir / ".candidate.mp3"
        staged.write_bytes(b"ready")
        audio = audio_dir / "output.mp3"
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        app.prepare_media_receipt("audio_only_files", self.urls[0], staged, audio)
        app.load_download_log()
        self.assertFalse(app.should_skip_downloaded(self.urls[0]))
        staged.rename(audio)
        app.load_download_log()
        self.assertTrue(app.should_skip_downloaded(self.urls[0]))
        app.settings["output_mode"] = "video"
        self.assertFalse(app.should_skip_downloaded(self.urls[0]))
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        video = self.root / "Видео" / "output.mp4"
        video.parent.mkdir()
        video.write_bytes(b"output")
        app.prepare_media_receipt("video_files", self.urls[0], video, video)
        app.load_download_log()
        self.assertFalse(app.should_skip_downloaded(self.urls[0]))
        app._change_active_batch(url=self.urls[0])
        app.load_download_log()
        self.assertTrue(app.should_skip_downloaded(self.urls[0]))

    def test_audio_direct_command_with_real_yt_dlp_selector(self):
        from tests.test_download_quality_audio import QualityTests
        app = self.app
        app.settings["output_mode"] = "audio"
        app.build_youtube_ejs_args = Mock(return_value=[])
        url = "https://youtu.be/abcdefghijk"
        cmd = build_ytdlp_download_command(app, url, {"args": []}, [], self.root, [])[0]
        self.assertNotIn("--write-sub", cmd)
        self.assertIn("--continue", cmd)
        self.assertIn("--part", cmd)
        self.assertIn("--abort-on-unavailable-fragments", cmd)
        fixture = QualityTests()
        args = cmd[cmd.index("-f"):cmd.index("-S")+2]
        self.assertEqual(fixture.select(fixture.formats(), format_args=args)["format_id"], "audio")
        app.settings["output_mode"] = "video"
        cmd = build_ytdlp_download_command(app, url, {"args": []}, [], self.root, [])[0]
        result = fixture.select(fixture.formats(), format_args=cmd[cmd.index("-f"):cmd.index("-S")+2])
        self.assertEqual([item["format_id"] for item in result["requested_formats"]], ["webm-1080-best", "audio"])

    def test_real_numeric_resume_pair_has_priority_and_numeric_rejected_video_is_excluded(self):
        from tests.test_download_quality_audio import QualityTests
        from src.downloads.youtube_candidate_formats import exclude_downloaded_lower_formats
        app = self.app
        app.build_youtube_ejs_args = Mock(return_value=[])
        url = "https://youtu.be/abcdefghijk"
        workspace = app.open_video_download_workspace(self.root, url, "abcdefghijk")
        fixture = QualityTests()
        formats = fixture.formats()
        for fmt, ident in zip(formats, ("136", "137", "299", "313", "140", "18")):
            fmt["format_id"] = ident
        formats.append(dict(formats[4], format_id="251", abr=256))
        part = workspace / f"ZVD-{workspace.name[10:18]} [native-https+https-137+140] title.f137.mp4.part"
        part.write_bytes(b"partial bytes")
        def select(catalog, cmd):
            return fixture.select(catalog, format_args=cmd[cmd.index("-f"):cmd.index("-S")+2])
        cmd = build_ytdlp_download_command(app, url, {"args": []}, [], workspace, [])[0]
        self.assertEqual([x["format_id"] for x in select(formats, cmd)["requested_formats"]], ["137", "140"])
        changed = [dict(x, height=720) if x["format_id"] == "137" else x for x in formats]
        self.assertEqual(select(changed, cmd)["requested_formats"][0]["format_id"], "299")
        excluded = exclude_downloaded_lower_formats(cmd, {"136"})
        lower = [x for x in formats if x["height"] < 1080]
        self.assertEqual(select(lower, excluded)["format_id"], "18")
        self.assertEqual(part.read_bytes(), b"partial bytes")

    def test_network_throttle_respects_upper_bound_and_recovers(self):
        caps = queue_capabilities(self.app)
        self.assertEqual(caps.slots(2), 2)
        caps.network_stalled()
        caps.network_stalled()
        self.assertEqual(caps.slots(2), 1)
        caps.transfer_completed()
        self.assertEqual(caps.slots(2), 1)
        caps.transfer_completed()
        self.assertEqual(caps.slots(2), 2)
        self.assertEqual(caps.slots(1), 1)

    def test_tiny_failed_increments_keep_bytes_without_extending_retry_budget(self):
        before = {"track.part": 5000000}
        budget = RetryBudget(deferred=True)
        for size in (15, 3, 1, 1):
            after = {"track.part": before["track.part"] + size * 1024}
            gained, useful = transfer_growth(before, after, 75)
            self.assertEqual(gained, size * 1024)
            self.assertFalse(useful)
            budget.failed(75, network=True, progressed=useful)
            before = after
        self.assertEqual(budget.network_stalled_sec, 300)
        self.assertTrue(budget.exhausted())
        self.assertEqual(transfer_growth(before, {"track": before["track.part"]}, 1), (0, False))
        self.assertTrue(transfer_growth(before, {"track.part": 9000000}, 120)[1])

    def test_subsequent_queues_do_not_reopen_terminal_incidents(self):
        app = make_diagnostic_app(self.root)
        url = "https://youtu.be/abcdefghijk"
        for index, result in enumerate(("completed", "failed", "cancelled"), 1):
            app.download_start_time = index
            app.record_problem("timed out", "WARNING", "yt_dlp_download_attempt", {"url": url})
            if result == "completed":
                app.record_download_recovery(url, "verified.mp4")
            app.write_problem_session_summary(result, {"queued_url_count": 1})
        transitions = [json.loads(line) for line in app.problem_incidents_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len({t["incident_id"] for t in transitions}), 3)
        self.assertEqual([row["status"] for row in transitions],
                         ["detected", "recovered", "detected", "failed", "detected", "cancelled"])
        self.assertEqual(json.loads(app.problem_validation_report_file.read_text(encoding="utf-8"))["status"], "passed")

    def test_skipped_strategy_never_closes_incident_and_final_result_closes_once(self):
        app = make_diagnostic_app(self.root)
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        context = {"url": url, "strategy": "test"}
        app.record_download_recovery(url, "unnecessary.mp4")
        self.assertFalse(app.problem_incident_records)
        app.record_problem("timed out", "WARNING", "yt_dlp_download_attempt", context)
        app.record_problem("skipped", "INFO", "yt_dlp_strategy_skipped", context)
        self.assertEqual(len(app.problem_unresolved_entries), 1)
        app.record_problem("timed out", "WARNING", "yt_dlp_download_attempt", context)
        app.record_download_recovery(url, "verified.mp4")
        app.record_download_recovery(url, "verified.mp4")
        self.assertEqual(app.problem_resolution_count, 1)
        states = [json.loads(line)["status"] for line in app.problem_incidents_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(states, ["detected", "retrying", "recovered"])
        app.write_problem_session_summary("completed", {"queued_url_count": 1})
        self.assertEqual(json.loads(app.problem_validation_report_file.read_text(encoding="utf-8"))["status"], "passed")
