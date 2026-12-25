import subprocess
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
from src.audio.split import audio_job_timeout, _part_input
from src.core.ffmpeg_progress import AudioProgressWatchdog
from tests import test_fast_audio


class LongAudioRecoveryTests(unittest.TestCase):
    def test_duration_scaled_timeout(self):
        for hours in (10, 30, 60, 100):
            self.assertGreater(audio_job_timeout(hours * 3600, 1800), 1800)
        self.assertLess(audio_job_timeout(10 * 3600, 1800), audio_job_timeout(60 * 3600, 1800))
        self.assertEqual(audio_job_timeout(30, 1800), 1800)
        with self.assertRaises(ValueError):
            audio_job_timeout(float("nan"), 1800)

    def test_part_selects_only_overlapping_tracks(self):
        self.assertEqual(_part_input([100, 200, 300], 90, 320), (0, 3, 90, 320))
        self.assertEqual(_part_input([100, 200, 300], 100, 300), (1, 2, 0, 200))
        self.assertEqual(_part_input([100, 200, 300], 310, 600), (2, 3, 10, 300))

    def test_watchdog_requires_real_progress(self):
        watchdog = AudioProgressWatchdog(0, stall_seconds=600)
        self.assertFalse(watchdog.stalled(599, 0, 0))
        self.assertTrue(watchdog.stalled(600, 0, 0))
        self.assertFalse(watchdog.stalled(601, 10, 0))
        self.assertFalse(watchdog.stalled(1200, 10, 100))
        self.assertTrue(watchdog.stalled(1800, 10, 100))
        self.assertFalse(watchdog.stalled(1801, 11, 100))

    def test_watchdog_allows_long_initial_trim(self):
        watchdog = AudioProgressWatchdog(0, leadin_seconds=36000)
        self.assertFalse(watchdog.stalled(601, 0, 0))
        self.assertTrue(watchdog.stalled(3120, 0, 0))
        self.assertFalse(watchdog.stalled(3200, 1, 1024))
        self.assertTrue(watchdog.stalled(3800, 1, 1024))

    def fixture(self):
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("FFmpeg required")
        fixture = test_fast_audio.FastAudioTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_resume_reuses_verified_part(self):
        fixture = self.fixture()
        paths = fixture.tracks()
        app = fixture.app
        attempts = []
        def interrupted(cmd, timeout, operation, context):
            if operation == "split_audio_file":
                attempts.append(Path(cmd[-1]).name)
                if len(attempts) == 2:
                    raise subprocess.TimeoutExpired(cmd, timeout)
            return fixture.run_tool(cmd, timeout, operation, context)
        playlist = fixture.root / "source.txt"
        playlist.write_text("ffconcat version 1.0\n", encoding="utf-8")
        app.run_command = interrupted
        with patch("src.audio.split._LONG_AUDIO_SECONDS", 1):
            with self.assertRaises(subprocess.TimeoutExpired):
                app.split_audio_file(playlist, fixture.out, "готово", 1.5 / 3600,
                                     audio_files=paths, concat_samples=144000,
                                     concat_track_samples=[48000] * 3)
            self.assertFalse(list(fixture.out.glob("*.mp3")))
            checkpoint, = fixture.out.glob(".split_resume_*")
            foreign = checkpoint / "unrelated.txt"
            foreign.write_text("do not delete", encoding="utf-8")
            app.split_audio_file(playlist, fixture.out, "готово", 1.5 / 3600,
                                 audio_files=paths, concat_samples=144000,
                                 concat_track_samples=[48000] * 3)
            self.assertEqual(foreign.read_text(encoding="utf-8"), "do not delete")
        self.assertEqual(attempts, ["part_000.mp3", "part_001.mp3", "part_001.mp3"])
        fixture.check_parts()

    def test_timeout_direct_split_uses_fallback(self):
        fixture = self.fixture()
        paths = fixture.tracks()
        app = fixture.app
        attempts = []
        def timed_out(cmd, timeout, operation, context):
            if operation == "split_audio_file" and context["direct_concat"]:
                attempts.append(operation)
                raise subprocess.TimeoutExpired(cmd, timeout)
            return fixture.run_tool(cmd, timeout, operation, context)
        app.run_command = timed_out
        app.merge_audio_files(paths, str(fixture.root), "готово")
        self.assertEqual(attempts, ["split_audio_file"])
        self.assertEqual(fixture.ops.count("merge_audio_files"), 1)
        fixture.check_parts()


if __name__ == "__main__":
    unittest.main()
