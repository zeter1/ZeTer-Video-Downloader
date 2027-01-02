"""Exercise actual MP3 content, queue publication and cancellation without GUI or live network."""
import array
from datetime import datetime
import hashlib
import json
from tests.test_full_video_titles import TITLE, TITLE_FILE
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from src.application import VideoDownloader
from src.core.errors import CommandCancelledError
from src.core.concurrency import SafeCounter
from src.downloads.session_view import DownloadSessionView
from src.downloads.queue_state import read_batch
from tests import test_resume_media_parts


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)],
                          capture_output=True, timeout=20, check=True).stdout


def pcm(path):
    return array.array("h", ffmpeg("-i", path, "-map", "0:a:0", "-ar", "48000",
                                   "-ac", "1", "-f", "s16le", "pipe:1"))


def tone(samples, start):
    block = samples[round(start * 48000):round((start + 0.18) * 48000)]
    return sum(a <= 0 < b for a, b in zip(block, block[1:])) / 0.18


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class FastAudioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="звук ' тест ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audio = self.root / "Аудио"
        self.audio.mkdir()
        self.out = self.root / "Разбивка аудио"
        self.urls = ["https://vimeo.com/123456", "https://vimeo.com/567890"]
        self.ops = []
        app = self.app = VideoDownloader.__new__(VideoDownloader)
        app.file_lock = threading.Lock()
        app._batch_lock = threading.Lock()
        app.cancel_flag = threading.Event()
        app.settings = {"save_path": str(self.root), "download_subtitles": False, "skip_downloaded": False,
                        "merge_audio": True, "audio_quality": "192k", "split_hours": 1.5 / 3600}
        app.max_concurrent = 1
        app.subprocess_flags = 0
        app.download_threads = []
        app.total_files = SafeCounter(2)
        app.download_start_time = 0
        app.started_queues_dir = self.root / "queues"
        app.manual_processing_dir = self.root / "manual"
        app.run_command = self.run_tool
        for name in ("log", "file_logger", "record_problem", "update_progress", "finish_download",
                     "save_failed_downloads_session", "write_problem_session_summary"):
            setattr(app, name, Mock())
        app.get_proxy_url = Mock(return_value="")
        app.build_proxy_args = Mock(return_value=[])
        app.mask_proxy_url = Mock(return_value="")
        app.youtube_ejs_status_text = Mock(return_value="local")
        app.proxy_status_text = Mock(return_value="local")

    def run_tool(self, cmd, timeout, operation, context):
        self.ops.append(operation)
        self.assertIn(cmd[0], ("ffmpeg", "ffprobe"))
        return subprocess.run(cmd, capture_output=True, timeout=20, text=True, encoding="utf-8", errors="replace")

    def tracks(self):
        paths = []
        for i, freq in enumerate((440, 660, 880)):
            path = self.audio / f"тон '{i}.mp3"
            ffmpeg("-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration=1",
                   "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", path)
            paths.append(str(path))
        return paths

    def check_parts(self):
        parts = sorted(self.out.glob("готово_Часть_*.mp3"))
        self.assertEqual(len(parts), 2)
        wave = [pcm(path) for path in parts]
        self.assertEqual([len(x) for x in wave], [72000, 72000])
        for offset, freq in ((.1, 440), (.72, 440), (1.15, 660), (1.57, 660), (2.12, 880), (2.75, 880)):
            self.assertAlmostEqual(tone(wave[0]+wave[1], offset), freq, delta=8)

    def test_direct_concat_split_exact_cuts_content_order_and_restart(self):
        paths = self.tracks()
        before = [hashlib.sha256(Path(p).read_bytes()).digest() for p in paths]
        app = self.app
        app.begin_download_batch(self.urls, self.urls, str(self.root), datetime.now().astimezone())
        app.merge_audio_files(paths, str(self.root), "готово")
        self.assertEqual(self.ops.count("split_audio_file"), 1)
        self.assertNotIn("merge_audio_files", self.ops)
        self.check_parts()
        self.assertEqual(before, [hashlib.sha256(Path(p).read_bytes()).digest() for p in paths])
        app._batch = read_batch(app._batch_path)
        self.assertTrue(app.has_batch_merge_result(paths))
        self.assertFalse(app.has_batch_merge_result(paths[::-1]))

    def test_invalid_direct_candidate_falls_back_before_publication(self):
        paths = self.tracks()
        def damage(cmd, timeout, op, context):
            if op == "split_audio_file" and context["direct_concat"]:
                self.ops.append("damaged")
                Path(cmd[-1]).write_bytes(b"partial")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return self.run_tool(cmd, timeout, op, context)
        self.app.run_command = damage
        self.app.merge_audio_files(paths, str(self.root), "готово")
        self.assertEqual(self.ops.count("damaged"), 1)
        self.assertEqual(self.ops.count("merge_audio_files"), 1)
        self.check_parts()

    def test_cancel_during_direct_output_and_publication_error_never_retry(self):
        paths = self.tracks()
        def cancel(cmd, timeout, op, context):
            if op == "split_audio_file":
                self.app.cancel_flag.set()
                raise CommandCancelledError("fixture")
            return self.run_tool(cmd, timeout, op, context)
        self.app.run_command = cancel
        with self.assertRaises(CommandCancelledError):
            self.app.merge_audio_files(paths, str(self.root), "готово")
        self.app.cancel_flag.clear()
        self.app.run_command = self.run_tool
        self.app.prepare_batch_merge_receipt = Mock(side_effect=OSError("fixture disk failure"))
        with self.assertRaises(OSError):
            self.app.merge_audio_files(paths, str(self.root), "готово")
        self.assertNotIn("merge_audio_files", self.ops)
        self.assertFalse(list(self.out.glob("*.mp3")))
        self.assertTrue(all(Path(path).exists() for path in paths))

    def test_audio_only_download_convert_resume_without_video_and_preserve_unrelated_part(self):
        app = self.app
        app.settings.update(output_mode="audio", merge_audio=False)
        url = self.urls[0]
        app._dashboard_session = DownloadSessionView([url])
        app._dashboard_session.telemetry.configure(1, False, False, mode="audio")
        app.begin_download_batch([url], [url], str(self.root), datetime.now().astimezone())
        created = {}
        def local(cmd, timeout, op, context):
            if op != "yt_dlp_download":
                return self.run_tool(cmd, timeout, op, context)
            self.ops.append(op)
            self.assertIn("bestaudio", cmd[cmd.index("-f")+1])
            target = test_resume_media_parts.ResumeMediaPartsTests.media_path(cmd).with_suffix(".m4a")
            created["track"] = target
            (target.parent / TITLE_FILE).write_text(json.dumps(TITLE) + "\n", encoding="utf-8")
            created["foreign"] = target.parent / "чужой.part"
            created["foreign"].write_bytes(b"partial")
            ffmpeg("-f", "lavfi", "-i", "sine=frequency=770:sample_rate=48000:duration=2",
                   "-c:a", "aac", "-b:a", "128k", target)
            return subprocess.CompletedProcess(cmd, 0, f"[ZVD_RESULT] {target}\n[ZVD_DURATION] 2", "")
        app.run_command = local
        plan = ([{"name": "local", "args": []}], [], "1")
        with patch("src.downloads.youtube_downloader.build_ytdlp_strategy_plan", return_value=plan):
            app.download_manager([url])
        self.assertEqual(app.download_outcome, "completed", (self.ops, app.record_problem.call_args_list))
        self.assertFalse((self.root / "Видео").exists())
        self.assertFalse(created["track"].exists())
        self.assertEqual(created["foreign"].read_bytes(), b"partial")
        target, = self.audio.glob("*.mp3")
        self.assertEqual(target.name, TITLE + ".mp3")
        self.assertFalse((created["track"].parent / TITLE_FILE).exists())
        self.assertAlmostEqual(tone(pcm(target), .3), 770, delta=8)
        self.assertEqual(app._dashboard_session.media_paths(url), (None, target))
        self.assertEqual(dict(app._dashboard_session.snapshot()[1])[url][0], "mp3")
        app._batch = read_batch(app._batch_path)
        self.assertEqual(app._unfinished_batch_urls(app._batch), [])
        app._batch["status"] = "active"
        app.download_manager([])
        self.assertEqual(self.ops.count("yt_dlp_download"), 1)
        self.assertEqual(self.ops.count("convert_video_to_audio"), 1)
        self.assertEqual(list(self.audio.glob("*.mp3")), [target])
