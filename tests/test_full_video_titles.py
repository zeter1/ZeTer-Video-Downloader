"""Regression tests for complete yt-dlp titles without real network downloads."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.test_resume_media_parts import SyntheticDownloader
from tests import test_resume_media_parts


TITLE = "\u041f\u043e\u043b\u043d\u043e\u0435 \u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435 " + "\u0434" * 75 + " 100% \U0001f680"
TITLE_FILE = ".zvd-title.jsonl"


class FullVideoTitleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="zvd-title-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.url = "https://example.invalid/video"

    def run_download(self, *, low_quality=False):
        from unittest.mock import patch
        seen = []

        def download(command, *_args):
            selected = test_resume_media_parts.ResumeMediaPartsTests.media_path(command)
            seen.append(command)
            (selected.parent / TITLE_FILE).write_text(
                json.dumps(TITLE, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            selected.write_bytes(b"video" * 500)
            selected.with_suffix(".en.vtt").write_bytes(b"WEBVTT\n\nTitle\n")
            return subprocess.CompletedProcess(command, 0, f"[ZVD_RESULT] {selected}", "")

        app = SyntheticDownloader(self.root, download)
        app.settings["download_subtitles"] = True
        if low_quality:
            app.get_video_dimensions.return_value = (640, 360)
        plan = ([{"name": "synthetic", "args": []}], [], "1")
        with patch("src.downloads.youtube_downloader.build_ytdlp_strategy_plan", return_value=plan):
            result = app.method_yt_dlp(self.url)
        return app, result, seen

    def test_video_uses_full_original_title_and_subtitles(self):
        app, result, seen = self.run_download()
        self.assertIsNotNone(result)
        path = Path(result)
        self.assertEqual(path.name, TITLE + ".mp4")
        self.assertTrue(path.with_suffix(".en.vtt").is_file())
        self.assertIn("--print-to-file", seen[0])
        index = seen[0].index("--print-to-file")
        self.assertEqual(seen[0][index + 1], "before_dl:%(title)j")
        self.assertEqual(Path(seen[0][index + 2]).name, TITLE_FILE)
        self.assertFalse(list((path.parent / "_temp_downloads").glob("*/" + TITLE_FILE)))

    def test_quality_fallback_preserves_full_title(self):
        _, result, _ = self.run_download(low_quality=True)
        self.assertIsNotNone(result)
        self.assertEqual(Path(result).name, TITLE + ".mp4")
        self.assertTrue(Path(result).with_suffix(".en.vtt").is_file())

    def test_recovered_ready_file_uses_metadata_without_network(self):
        from unittest.mock import Mock
        app = SyntheticDownloader(self.root, Mock())
        app.has_audio_stream = Mock(return_value=True)
        video_dir = self.root / "\u0412\u0438\u0434\u0435\u043e"
        video_dir.mkdir()
        workspace = app.open_video_download_workspace(video_dir, self.url, None)
        short = workspace / ("ZVD-" + workspace.name.split("-")[2][:8] + " [native-https-18] old.mp4")
        short.write_bytes(b"video" * 500)
        (workspace / TITLE_FILE).write_text(json.dumps(TITLE) + "\n", encoding="utf-8")
        result = app.method_yt_dlp(self.url)
        self.assertIsNotNone(result)
        self.assertEqual(Path(result).name, TITLE + ".mp4")
        app.run_command.assert_not_called()


    def test_long_path_and_collision_keep_subtitle_suffix_and_unicode(self):
        from src.downloads.files import DownloadFilesMixin
        from src.core.media_titles import fit_media_path
        desired = self.root / ("\U0001f680" * 170 + ".mp4")
        subtitle = self.root / "source.vtt"
        subtitle.write_bytes(b"fixture")
        app = DownloadFilesMixin()
        fitted = app.make_unique_media_path(desired, subtitles={".en.vtt": subtitle})
        self.assertEqual(fitted, fit_media_path(desired, subtitle_suffixes=(".en.vtt",)))
        self.assertLess(len(fitted.stem), 170)
        fitted.write_bytes(b"previous")
        duplicate = app.make_unique_media_path(desired, subtitles={".en.vtt": subtitle})
        self.assertTrue(duplicate.stem.endswith(" (2)"))
        self.assertNotEqual(fitted, duplicate)
        self.assertEqual(fitted.read_bytes(), b"previous")
        for path in (fitted, duplicate):
            sidecar = path.with_suffix(".en.vtt")
            if os.name == "nt":
                self.assertLessEqual(len(str(sidecar).encode("utf-16-le")) // 2, 259)
            else:
                self.assertLessEqual(len(os.fsencode(sidecar.name)), 255)

    def test_sanitization_and_foreign_metadata(self):
        from src.core.media_titles import safe_title_stem, original_download_title, title_metadata_for_command
        self.assertEqual(safe_title_stem("CON."), "_CON")
        self.assertEqual(safe_title_stem("a/b:c?  "), "a_b_c_")
        self.assertEqual(safe_title_stem(TITLE), TITLE)
        (self.root / TITLE_FILE).write_text(json.dumps(TITLE), encoding="utf-8")
        self.assertIsNone(original_download_title(self.root / "foreign.mp4"))
        self.assertIsNone(title_metadata_for_command(self.root))

    def test_playlist_preserves_all_title_fragments(self):
        from src.ui.playlist_import import PlaylistImportMixin
        title = "A" * 120 + " " + "B" * 100
        renderer = {"title": {"runs": [{"text": title[:121]}, {"text": title[121:]}]}}
        self.assertEqual(PlaylistImportMixin().extract_title_from_renderer(renderer), title)


if __name__ == "__main__":
    unittest.main()
