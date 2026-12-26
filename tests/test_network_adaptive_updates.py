"""Regression coverage for queue-wide network pressure and managed yt-dlp updates."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.downloads.youtube_queue_policy import QueueCapabilities


class AdaptiveNetworkTests(unittest.TestCase):
    def test_one_video_does_not_reduce_parallelism(self):
        state = QueueCapabilities()
        for _ in range(5):
            state.network_stalled("one")
        self.assertEqual(state.slots(2), 2)
        state.network_stalled("two")
        self.assertEqual(state.slots(2), 1)
        state.network_stalled("three")
        self.assertTrue(state.network_pressure("four"))
        self.assertFalse(state.network_pressure("three"))
        state.transfer_completed()
        state.transfer_completed()
        self.assertEqual(state.slots(2), 2)
        self.assertFalse(state.network_pressure("four"))

    def test_demote_repeated_stalls_but_keep_protocol_slots(self):
        state = QueueCapabilities()
        bad = {"name": "bad"}
        good = {"name": "good"}
        other = {"name": "any", "fallback_format": True}
        progressive = {"name": "progressive", "progressive_format": True}
        for url in ("a", "b", "c"):
            state.observe(bad, url, stalled_network=True)
        for url in ("a", "b"):
            state.observe(good, url, success=True)
        self.assertEqual(state.order_strategies([bad, other, good, progressive]),
                         [good, other, bad, progressive])
        state.observe(bad, "d", success=True)
        self.assertIn(bad, state.order_strategies([bad, good, other, progressive]))

    def test_useful_progress_restores_slot_without_counting_same_url_twice(self):
        state = QueueCapabilities()
        state.network_stalled("a")
        state.network_stalled("b")
        self.assertEqual(state.slots(2), 1)
        state.transfer_progressed("c")
        state.transfer_progressed("c")
        self.assertEqual(state.slots(2), 1)
        self.assertFalse(state.network_pressure("d"))
        state.transfer_completed("d")
        self.assertEqual(state.slots(2), 2)

    def test_slow_fallback_does_not_jump_ahead_of_fast_full_hd(self):
        state = QueueCapabilities()
        fast = {"name": "fast"}
        slow = {"name": "slow", "fallback_format": True, "socket_timeout": 90}
        other = {"name": "other"}
        progressive = {"name": "progressive", "progressive_format": True}
        for url in ("a", "b", "c"):
            state.observe(fast, url, stalled_network=True)
        self.assertEqual(state.order_strategies([fast, slow, other, progressive]),
                         [other, fast, slow, progressive])


class ManagedUpdateTests(unittest.TestCase):
    def test_asset_is_pinned_and_digest_mandatory(self):
        from src.core.ytdlp_update import parse_latest_release
        asset = {"name": "yt-dlp.exe", "state": "uploaded",
                 "digest": "sha256:" + "a" * 64,
                 "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/yt-dlp.exe"}
        release = {"tag_name": "2026.12.12", "assets": [asset]}
        self.assertEqual(parse_latest_release(release)["version"], "2026.12.12")
        for change in ({"digest": ""}, {"browser_download_url": "https://evil.example/yt-dlp.exe"}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    parse_latest_release(dict(release, assets=[dict(asset, **change)]))

    def test_verified_stage_is_invisible_until_publish_and_bad_hash_preserves_old(self):
        from src.core.ytdlp_update import stage_release, publish_stage, resolve_ytdlp
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = b"MZ" + b"x" * 4096
            release = {"version": "2026.12.12", "digest": hashlib.sha256(data).hexdigest(),
                       "url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/yt-dlp.exe"}
            def opener(*args, **kwargs):
                return io.BytesIO(data)
            with patch("src.core.ytdlp_update.read_version", return_value="2026.12.12"):
                stage = stage_release(release, root, opener=opener)
                self.assertEqual(resolve_ytdlp(root), "yt-dlp")
                installed = publish_stage(stage, root)
                self.assertEqual(Path(resolve_ytdlp(root)), installed)
                self.assertEqual(installed.read_bytes(), data)
                bad = dict(release, version="2026.12.13", digest="0" * 64,
                           url="https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.13/yt-dlp.exe")
                with self.assertRaises(ValueError):
                    stage_release(bad, root, opener=opener)
                self.assertEqual(Path(resolve_ytdlp(root)), installed)
                self.assertFalse(list((root / "runtime-tools").glob(".stage-*")))


class UpdateConsentTests(unittest.TestCase):
    def make_app(self):
        from src.ui.update_controls import UpdateControlsMixin
        app = UpdateControlsMixin()
        app.root = Mock()
        app.app_dir = Path("test-root")
        app.settings = {"auto_check_updates": True}
        app.is_downloading = False
        app.file_logger = Mock()
        app.log = Mock()
        app._ytdlp_worker = Mock()
        return app

    def test_check_does_not_download_and_disabled_setting_is_respected(self):
        app = self.make_app()
        app.settings["auto_check_updates"] = False
        app.check_ytdlp_updates()
        app._ytdlp_worker.assert_not_called()
        app.settings["auto_check_updates"] = True
        app.check_ytdlp_updates()
        task, done = app._ytdlp_worker.call_args.args
        release = {"version": "2026.12.12"}
        app._offer_ytdlp_update = Mock()
        with patch("src.ui.update_controls.check_latest", return_value=("2026.12.01", release)) as check, \
                patch("src.ui.update_controls.stage_release") as stage:
            done(True, task())
            check.assert_called_once_with(app.app_dir)
            stage.assert_not_called()
            app._offer_ytdlp_update.assert_called_once_with("2026.12.01", release)

    def test_dialog_buttons_are_real_and_later_does_not_install(self):
        app = self.make_app()
        app._start_confirmed_ytdlp_update = Mock()
        release = {"version": "2026.12.12"}
        with patch("src.ui.update_controls.tk.Toplevel") as top, \
                patch("src.ui.update_controls.ttk") as widgets:
            app._offer_ytdlp_update("2026.12.01", release)
            actions = {call.kwargs["text"]: call.kwargs["command"] for call in widgets.Button.call_args_list}
            self.assertEqual(set(actions), {"Обновить", "Позже"})
            actions["Позже"]()
            app._start_confirmed_ytdlp_update.assert_not_called()
            self.assertIsNone(app._ytdlp_offer)
            widgets.Button.reset_mock()
            app._offer_ytdlp_update("2026.12.01", release)
            actions = {call.kwargs["text"]: call.kwargs["command"] for call in widgets.Button.call_args_list}
            actions["Обновить"]()
            self.assertEqual(app._ytdlp_pending_release, release)
            app._start_confirmed_ytdlp_update.assert_called_once()

    def test_accepted_update_waits_for_idle_and_activation_waits_again(self):
        app = self.make_app()
        release = {"version": "2026.12.12"}
        app._ytdlp_pending_release = release
        app.is_downloading = True
        app._start_confirmed_ytdlp_update()
        app._ytdlp_worker.assert_not_called()
        self.assertEqual(app.root.after.call_args.args[1], app._start_confirmed_ytdlp_update)
        app.is_downloading = False
        app._start_confirmed_ytdlp_update()
        task, done = app._ytdlp_worker.call_args.args
        staged = (Path("stage"), release["version"])
        with patch("src.ui.update_controls.stage_release", return_value=staged) as stage, \
                patch("src.ui.update_controls.publish_stage", return_value=Path("installed.exe")) as publish:
            value = task()
            stage.assert_called_once_with(release, app.app_dir)
            app.is_downloading = True
            done(True, value)
            publish.assert_not_called()
            app.is_downloading = False
            app.root.after.call_args.args[1]()
            publish.assert_called_once_with(staged, app.app_dir)
            self.assertIsNone(app._ytdlp_pending_release)


if __name__ == "__main__":
    unittest.main()
