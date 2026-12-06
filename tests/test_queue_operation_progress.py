import unittest
from src.downloads.session_view import DownloadSessionView
from src.core.ffmpeg_progress import parse_progress

class OperationProgressTests(unittest.TestCase):
    def test_merge_is_separate_from_completed_video_rows(self):
        view = DownloadSessionView(["one"])
        view.update("one", "video", "a.mp4")
        view.audio("a.mp4", "done", "a.mp3")
        view.phase("Объединение аудио")
        view.operation("Объединение аудио", "2 MP3", duration=100)
        view.operation_sample(40, "2x")
        title, detail, pct, speed, url = view.operation_snapshot()
        self.assertEqual((title, detail, pct, speed, url),
                         ("Объединение аудио", "2 MP3", 40, "2x", None))
        self.assertEqual(dict(view.snapshot()[1])["one"][0], "done")
        view.phase("Останавливаю обработку…")
        view.operation_sample(80, "2x")
        self.assertIsNone(view.operation_snapshot())
        view.finish("cancelled")
        self.assertIsNone(view.operation_snapshot())

    def test_conversion_and_validation(self):
        view = DownloadSessionView(["one"])
        view.update("one", "video", "a.mp4")
        view.phase("Создание MP3")
        view.operation("Создание MP3", "1 из 2", duration=10, video="a.mp4")
        view.operation_sample(12, "3x")
        self.assertEqual(view.operation_snapshot()[2:], (99, "3x", "one"))
        view.operation("Проверка MP3", "1 из 2", video="a.mp4")
        self.assertIsNone(view.operation_snapshot()[2])
        view.finish("failed")
        self.assertIsNone(view.operation_snapshot())

    def test_ffmpeg_output_time_is_microseconds(self):
        self.assertEqual(parse_progress("out_time_us=1250000\nspeed= 2.5x\nprogress=continue\n"),
                         (1.25, "2.5x"))
        self.assertEqual(parse_progress("out_time_us=N/A\nspeed=N/A\nprogress=continue\n"),
                         (None, ""))
        self.assertEqual(parse_progress("out_time_us=4000000\nprogress=continue\nout_time_us=9000000\n"),
                         (4, ""))
