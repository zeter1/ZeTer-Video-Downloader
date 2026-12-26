"""Одна задача скачивания и её worker-wrapper."""

import math
from pathlib import Path
from time import monotonic
import threading
import traceback

from src.core.concurrency import ThreadSafeList
from src.core.constants import AUDIO_DURATION_TOLERANCE_SEC, LOG_CATEGORY_DOWNLOAD_FAILED
from src.core.errors import CommandCancelledError, ProblematicDownloadSkipped
from src.core.session_settings import output_mode


_YOUTUBE_DOWNLOAD_START_INTERVAL_SEC = 3.0


class DownloadTaskMixin:
    def _wait_for_download_start(self, url: str) -> bool:
        if not self.is_youtube_url(url):
            return not self.cancel_flag.is_set()

        while not self.cancel_flag.is_set():
            with self.youtube_strategy_state_lock:
                now = monotonic()
                delay = getattr(self, "_next_youtube_download_start", now) - now
                if delay <= 0:
                    self._next_youtube_download_start = now + _YOUTUBE_DOWNLOAD_START_INTERVAL_SEC
                    return True
            if self.cancel_flag.wait(delay):
                break
        return False

    def download_single_video(self, url: str, index: int,
                               downloaded_videos: ThreadSafeList,
                               failed_urls: ThreadSafeList,
                               problematic_downloads: ThreadSafeList, *, count_progress: bool = True) -> str | None:
        dashboard = getattr(self, "_dashboard_session", None)
        status = "failed"
        ready_path = None
        try:
            if dashboard is not None:
                dashboard.update(url, "starting")
            self.log(f"📥 [{index + 1}/{self.total_files.value()}]: {url}")

            if not self.validate_url(url):
                self.log(
                    f"❌ Неверный формат URL: {url}",
                    "ERROR",
                    category=LOG_CATEGORY_DOWNLOAD_FAILED,
                )
                failed_urls.append(url)
                return

            if self.should_skip_downloaded(url):
                status = "skipped"
                self.log("⏭️ Пропущено (уже скачано)", "WARNING")
                return

            if not self._wait_for_download_start(url):
                return

            if dashboard is not None:
                dashboard.update(url, "downloading")
            result = self.run_yt_dlp_with_download_slot(url)

            mode = output_mode(self)
            if result and mode == "audio":
                source, duration = result
                if dashboard is not None:
                    dashboard.update(url, "checking")
                decoded = self.get_decoded_audio_duration(Path(source))
                expected = self.get_media_duration(source)
                try:
                    reported = float(duration)
                except (TypeError, ValueError):
                    reported = None
                if (not decoded or not math.isfinite(decoded) or not expected or not math.isfinite(expected)
                        or abs(decoded - expected) >= AUDIO_DURATION_TOLERANCE_SEC
                        or (reported is not None and (not math.isfinite(reported)
                            or abs(decoded - reported) >= AUDIO_DURATION_TOLERANCE_SEC))):
                    failed_urls.append(url)
                    self.record_problem("Звуковая дорожка неполная или повреждена", "ERROR",
                                        "audio_source_invalid", {"url": url})
                    return
                downloaded_videos.append(source)
                status, ready_path = "audio_source", source
            elif result and self.wait_for_file(result):
                if dashboard is not None:
                    dashboard.update(url, "checking")
                is_valid, reason = self.validate_downloaded_video(result, url)
                if is_valid:
                    self.log(f"✅ Проверка скачанного видео: {reason}", "SUCCESS")
                    if not self._change_active_batch(url=url):
                        self._queue_history_error = True
                    # После успешного файла удаляем .part/.ytdl/.f137/.f140 хвосты этого ролика.
                    self.cleanup_download_temp_files(
                        Path(result).parent,
                        expected_video_id=self.extract_video_id(url),
                        final_video_path=result,
                        reason="download_success_validated"
                    )
                    downloaded_videos.append(result)
                    if mode == "both":
                        if self.save_download_log(url) is False:
                            self._queue_history_error = True
                            self.log("⚠️ Видео сохранено, но запись в историю не удалась", "WARNING")
                    else:
                        self.remember_mode_result(url, "video")
                    self.record_download_recovery(url, result)
                    status, ready_path = "video", result
                else:
                    failed_urls.append(url)
                    manual_video = self.move_video_to_manual_processing(
                        result, "downloaded_video_validation_failed"
                    )
                    self.log(
                        f"❌ Скачанный файл не прошёл проверку: {url} — {reason}",
                        "ERROR",
                        category=LOG_CATEGORY_DOWNLOAD_FAILED,
                    )
                    self.record_problem(
                        "Скачанный файл не прошёл проверку ffprobe и не записан в историю",
                        "ERROR", "downloaded_video_validation_failed",
                        {
                            "url": url,
                            "video_path": manual_video,
                            "original_video_path": result,
                            "reason": reason,
                        }
                    )
            else:
                if not self.cancel_flag.is_set():
                    failed_urls.append(url)
                    policy = getattr(self, "youtube_queue_capabilities", None)
                    if count_progress and policy is not None and policy.deferred(url):
                        status = "deferred"
                        self.log(f"Отложено для повторной попытки: {url}", "WARNING")
                        return
                    self.log(
                        f"❌ Не удалось скачать: {url}",
                        "ERROR",
                        category=LOG_CATEGORY_DOWNLOAD_FAILED,
                    )
                    self.record_problem(
                        "Видео не скачалось или файл не появился после yt-dlp",
                        "ERROR", "download_single_video_no_result",
                        {
                            "url": url,
                            "result_path": result,
                            "result_returned": bool(result),
                        }
                    )

        except CommandCancelledError:
            self.cancel_flag.set()
            raise
        except ProblematicDownloadSkipped as e:
            status = "problematic"
            item = e.to_log_item()
            item["index_in_session"] = index + 1
            item["total_in_session"] = self.total_files.value()
            problematic_downloads.append(item)
            self.log(
                f"⏭️ Пропущено проблемно скачиваемое видео: {e.url} — {e.reason}",
                "WARNING",
                category=LOG_CATEGORY_DOWNLOAD_FAILED,
            )
            self.record_problem(
                "Видео пропущено как проблемно скачиваемое и будет записано в отдельный txt",
                "WARNING", "download_single_video_problematic_skip",
                item
            )
        except KeyboardInterrupt:
            self.log("🛑 Загрузка прервана пользователем", "WARNING")
            raise
        except Exception as e:
            self.log(
                f"❌ Ошибка при скачивании {url}: {str(e)}",
                "ERROR",
                category=LOG_CATEGORY_DOWNLOAD_FAILED,
            )
            self.file_logger.error(f"download_single_video: {traceback.format_exc()}")
            self.record_problem(
                "Необработанное исключение worker-а скачивания",
                "ERROR", "download_single_video_exception",
                {
                    "url": url,
                    "index_in_session": index + 1,
                    "total_in_session": self.total_files.value(),
                    "cancelled": self.cancel_flag.is_set(),
                    "exception_stage": "download_single_video",
                },
                exception=e,
            )
            failed_urls.append(url)
        finally:
            if dashboard is not None:
                if self.cancel_flag.is_set() and status == "failed":
                    status = "cancelled"
                dashboard.update(url, status, ready_path)
            if count_progress and not self.cancel_flag.is_set():
                self.update_progress()
        return ready_path


    def download_single_video_task(self, url: str, index: int,
                                    downloaded_videos: ThreadSafeList,
                                    failed_urls: ThreadSafeList,
                                    problematic_downloads: ThreadSafeList, *, count_progress: bool = True) -> str | None:
        thread = threading.current_thread()
        self.download_threads.append(thread)
        try:
            if count_progress:
                return self.download_single_video(url, index, downloaded_videos, failed_urls, problematic_downloads)
            else:
                return self.download_single_video(url, index, downloaded_videos, failed_urls, problematic_downloads, count_progress=False)
        finally:
            self.download_threads.remove(thread)
