"""In-memory download status shared by workers and the queue view."""

from pathlib import Path
from threading import Lock
from src.downloads.processing_ledger import ProcessingLedger, ROW_EVENTS

DOWNLOAD_PHASE = "Скачивание видео"
DOWNLOAD_FAILURE_LABELS = {
    "reset": "Сетевой разрыв (10054)", "network": "Сетевая ошибка",
    "forbidden": "Отказ в доступе (403)", "auth": "Требуется авторизация",
    "format": "Формат недоступен", "unavailable": "Видео недоступно",
    "merge": "Ошибка объединения",
}


class DownloadSessionView:
    def __init__(self, urls, already_downloaded=()):
        self._lock = Lock()
        self._rows = dict.fromkeys(urls, ("waiting", ""))
        self._run_urls = set(self._rows)
        self._rows.update(dict.fromkeys(already_downloaded, ("skipped", "")))
        self._video_urls = {}
        self._video_paths = {}
        self._audio_paths = {}
        self._audio_errors = {}
        self._download_errors = {}
        self._result = None
        self._phase = DOWNLOAD_PHASE
        self._operation = None
        self.telemetry = ProcessingLedger()

    def phase(self, label):
        with self._lock:
            if label != self._phase:
                self._operation = None
                self.telemetry.clear_operation()
            self._phase = label

    def operation(self, title, detail="", *, duration=0, video=None, output=None):
        """One sequential audio operation; not a fake URL or video row."""
        with self._lock:
            if self._result is not None or self._phase.startswith("Останавливаю"):
                return
            url = self._video_urls.get(Path(video)) if video is not None else None
            self._operation = (title, detail, None, "", url, duration)
            self.telemetry.operation(title, detail, duration, output)
            if url is not None:
                self.telemetry.event(url, title)

    def operation_sample(self, seconds, speed):
        with self._lock:
            if self._operation is None:
                return
            title, detail, old, _, url, duration = self._operation
            pct = old
            if seconds is not None and duration > 0:
                pct = max(old or 0, min(99, max(0, 100 * seconds / duration)))
            self._operation = (title, detail, pct, speed, url, duration)
            self.telemetry.sample(seconds, speed)

    def finish_operation(self):
        with self._lock:
            self._operation = None
            self.telemetry.clear_operation()

    def operation_snapshot(self):
        with self._lock:
            return self._operation[:5] if self._operation is not None else None

    def set_download_error(self, url, code):
        with self._lock:
            self._download_errors[url] = DOWNLOAD_FAILURE_LABELS.get(code, "")

    def download_error(self, url):
        with self._lock:
            return self._download_errors.get(url, "")

    def update(self, url, status, path=None):
        with self._lock:
            self._run_urls.add(url)
            title = self._rows.get(url, ("", ""))[1]
            if path is not None:
                key = Path(path)
                if self._video_paths.get(url) != key:
                    self._video_urls.pop(self._video_paths.get(url), None)
                    self._audio_paths.pop(url, None)
                    self._audio_errors.pop(url, None)
                    self.telemetry.forget(url)
                if status != "audio_source":
                    self._video_paths[url] = key
                    title = key.stem
                self._video_urls[key] = url
            self._rows[url] = (status, title)
            if status in {"starting", "video", "audio_source", "skipped"}:
                self._download_errors.pop(url, None)
            self.telemetry.event(url, ROW_EVENTS.get(status, status))
            if path is not None and status in {"video","audio"}:
                self.telemetry.source(url, path, "MP4")
            self.telemetry.download_done(status, url)

    def ready_mp3(self, url, path):
        with self._lock:
            self._run_urls.add(url)
            self._rows[url] = "mp3", Path(path).stem
            self._audio_paths[url] = Path(path)
            self.telemetry.source(url, path, "MP3")
            self.telemetry.event(url, ROW_EVENTS["mp3"])

    def audio(self, video, status, audio_path=None, *, reason=""):
        with self._lock:
            url = self._video_urls.get(Path(video))
            if url is not None:
                if getattr(self.telemetry, "mode", None) == "audio" and status != "audio":
                    self._video_urls.pop(Path(video), None)
                    if status == "done":
                        status = "mp3"
                        self._rows[url] = status, Path(audio_path).stem
                self._rows[url] = status, self._rows[url][1]
                self.telemetry.event(url, ROW_EVENTS.get(status, status))
                if audio_path is not None:
                    self._audio_paths[url] = Path(audio_path)
                    self.telemetry.source(url, audio_path, "MP3")
                if status in {"done", "mp3"}:
                    self._audio_errors.pop(url, None)
                elif reason:
                    self._audio_errors[url] = reason

    def audio_error(self, url):
        with self._lock:
            return self._audio_errors.get(url, "")

    def media_paths(self, url):
        with self._lock:
            return self._video_paths.get(url), self._audio_paths.get(url)

    def forget_video(self, video):
        with self._lock:
            url = self._video_urls.pop(Path(video), None)
            if url is not None:
                self._video_paths.pop(url, None)
                self._audio_paths.pop(url, None)
                self.telemetry.forget(url)

    def for_audio_retry(self, url):
        with self._lock:
            retry = DownloadSessionView([url])
            retry._rows = self._rows.copy()
            retry._video_urls = self._video_urls.copy()
            retry._video_paths = self._video_paths.copy()
            retry._audio_paths = self._audio_paths.copy()
            retry._audio_errors = self._audio_errors.copy()
            retry._download_errors = self._download_errors.copy()
            retry._rows[url] = "audio", self._rows.get(url, ("", ""))[1]
            retry._audio_paths.pop(url, None)
            retry._phase = "Создание MP3"
            return retry

    def finish(self, outcome):
        labels = {
            "completed": "Обработка завершена",
            "failed": "Завершено с ошибками",
            "cancelled": "Обработка остановлена",
        }
        unfinished = "cancelled" if outcome == "cancelled" else "unfinished"
        with self._lock:
            for url in self._run_urls:
                status, title = self._rows[url]
                if status in {"waiting", "starting", "downloading", "checking", "audio", "audio_source", "deferred"}:
                    self._rows[url] = (unfinished, title)
            statuses = [self._rows[url][0] for url in self._run_urls]
            self._result = (
                sum(status in {"video", "done", "mp3"} for status in statuses),
                sum(status in {"failed", "audio_error", "audio_missing", "problematic", "unfinished", "invalid"}
                    for status in statuses),
            )
            self._phase = labels.get(outcome, "Сессия завершена")
            self._operation = None
            self.telemetry.finish(outcome)

    def snapshot(self):
        with self._lock:
            return self._phase, tuple(self._rows.items())

    def result_total(self):
        with self._lock:
            return len(self._run_urls)

    def result(self):
        with self._lock:
            return self._result


def initialize_download_progress(app, urls, already_done, *, resume_urls, retry_audio_url):
    """Restore the video counter without resubmitting completed links."""
    status_urls = [retry_audio_url] if retry_audio_url is not None else urls
    restored_urls = []
    if resume_urls is not None and retry_audio_url is None and app._batch["status"] != "audio_pending":
        pending = set(urls)
        restored_urls = [u for u in app._batch.get("urls", ()) if u not in pending]
    app._resume_completed_urls = restored_urls
    display_total = len(status_urls) + len(restored_urls)
    app.total_files.reset(display_total)
    app.completed_files.reset(len(restored_urls))
    if hasattr(app, "studio_queue_parent"):
        previous = getattr(app, "_dashboard_session", None)
        if retry_audio_url is not None and previous is not None:
            app._dashboard_session = previous.for_audio_retry(retry_audio_url)
        else:
            app._dashboard_session = DownloadSessionView(status_urls, [*already_done, *restored_urls])
            if retry_audio_url is not None:
                app._dashboard_session.phase("Создание MP3")
                app._dashboard_session.update(retry_audio_url, "audio")
    return status_urls, display_total
