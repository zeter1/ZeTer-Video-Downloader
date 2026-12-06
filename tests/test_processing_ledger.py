import unittest
from unittest.mock import patch
from src.downloads.session_view import DownloadSessionView
from src.downloads.processing_ledger import ProcessingLedger

class ProcessingTests(unittest.TestCase):
    def test_partial_download_and_failed_merge_never_success(self):
        ledger=ProcessingLedger()
        ledger.configure(2, True, True)
        ledger.begin("download", 2)
        ledger.advance("download", 2, 1)
        ledger.end("download", "partial")
        ledger.begin("convert", 1)
        ledger.advance("convert", 1, 0)
        ledger.end("convert")
        ledger.begin("merge", 1)
        ledger.operation("Merge", "2 files", 100, "result.mp3")
        ledger.sample(40, "2x")
        self.assertLess(ledger.snapshot()["percent"],100)
        ledger.finish("failed")
        snap=ledger.snapshot()
        self.assertEqual([s[2] for s in snap["stages"]],["partial","done","failed","not_run","not_run"])
        self.assertLess(snap["percent"],100)

    def test_success_and_retry_plan(self):
        ledger=ProcessingLedger()
        ledger.configure(0,False,False,retry=True)
        ledger.begin("convert",1)
        ledger.advance("convert",1,0)
        ledger.end("convert")
        self.assertLess(ledger.snapshot()["percent"],100)
        ledger.finish("completed")
        self.assertEqual(ledger.snapshot()["percent"],100)
        self.assertEqual(len(ledger.snapshot()["stages"]),1)

    def test_eta_stale_and_size(self):
        ledger=ProcessingLedger()
        ledger.configure(1,True,False)
        ledger.begin("merge",1)
        with patch("src.downloads.processing_ledger.monotonic",return_value=10):
            ledger.operation("Merge","",100,"output.mp3")
            ledger.sample(40,"2x")
            ledger.size(1024)
        with patch("src.downloads.processing_ledger.monotonic",return_value=12):
            op=ledger.snapshot()["operation"]
            self.assertEqual((op["eta"],op["size"],op["output"]),(30,1024,"output.mp3"))
        with patch("src.downloads.processing_ledger.monotonic",return_value=30):
            self.assertIsNone(ledger.snapshot()["operation"]["eta"])

    def test_history_and_attempts(self):
        view=DownloadSessionView(["one"])
        view.telemetry.configure(1,False,False)
        view.update("one","starting")
        view.telemetry.attempt("one")
        view.telemetry.download_line("one","[Merger] Merging formats into foo")
        view.telemetry.attempt("one")
        view.update("one","video","video.mp4")
        view.audio("video.mp4","audio")
        view.audio("video.mp4","done","audio.mp3")
        data=view.telemetry.file_snapshot("one")
        self.assertEqual(data["attempts"],2)
        self.assertIn("Объединение дорожек в MP4",[x[0] for x in data["events"]])
        self.assertEqual(data["events"][-1][0],"MP4 и MP3 готовы")

    def test_validation_does_not_move_progress_backwards(self):
        ledger=ProcessingLedger()
        ledger.configure(1,True,False)
        ledger.begin("merge",1)
        ledger.operation("Merge","",100)
        ledger.sample(98,"4x")
        previous=ledger.snapshot()["percent"]
        ledger.operation("Validate","",0)
        self.assertEqual(ledger.snapshot()["percent"],previous)
        self.assertIsNone(ledger.snapshot()["queue_eta"])

    def test_final_stage_eta_requires_real_completed_items(self):
        ledger=ProcessingLedger()
        ledger.configure(0,False,False,retry=True)
        with patch("src.downloads.processing_ledger.monotonic",return_value=10):
            ledger.begin("convert",4)
        with patch("src.downloads.processing_ledger.monotonic",return_value=30):
            ledger.advance("convert",2,0)
        with patch("src.downloads.processing_ledger.monotonic",return_value=35):
            self.assertEqual(ledger.snapshot()["queue_eta"],15)
        with patch("src.downloads.processing_ledger.monotonic",return_value=80):
            self.assertIsNone(ledger.snapshot()["queue_eta"])

    def test_cancel_does_not_invent_done_stages(self):
        ledger=ProcessingLedger()
        ledger.configure(3,True,True)
        ledger.begin("download",3)
        ledger.advance("download",1,0)
        ledger.finish("cancelled")
        self.assertEqual([s[2] for s in ledger.snapshot()["stages"]],["cancelled","not_run","not_run","not_run","not_run"])
