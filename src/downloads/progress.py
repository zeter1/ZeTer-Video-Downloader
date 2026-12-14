"""Прогресс, отмена, завершение и сохранение настроек перед запуском.

Автоматически выделено из прежнего модуля download_workflow.py без изменения тел методов.
"""

import time
import tkinter as tk

from src.core.constants import MAX_CONCURRENT_DL, MAX_SPLIT_HOURS
from src.core.session_settings import OUTPUT_MODES, output_mode, session_setting
from src.core.settings import normalize_audio_quality


class DownloadProgressMixin:
    def save_current_settings(self) -> None:
        try:
            concurrent_downloads = self.concurrent_var.get()
        except tk.TclError:
            concurrent_downloads = self.settings.get("concurrent_downloads", 2)
        try:
            split_hours = self.split_hours.get()
        except tk.TclError:
            split_hours = self.settings.get("split_hours", MAX_SPLIT_HOURS)
        try:
            concurrent_downloads = int(concurrent_downloads)
        except (TypeError, ValueError):
            concurrent_downloads = 2
        try:
            split_hours = int(split_hours)
        except (TypeError, ValueError):
            split_hours = MAX_SPLIT_HOURS

        mode = output_mode(self)
        if hasattr(self, "output_choice"):
            selected = self.output_choice.get()
            mode = next((key for key, label in OUTPUT_MODES.items() if label == selected), mode)
        self.settings.update({
            "output_mode": mode,
            "save_path": self.save_path.get(),
            "quality": "1080p",
            "audio_quality": normalize_audio_quality(session_setting(self, "audio_quality")),
            "concurrent_downloads": max(1, min(int(concurrent_downloads), MAX_CONCURRENT_DL)),
            "download_subtitles": self.download_subtitles.get(),
            "write_problem_logs": (
                self.write_problem_logs.get()
                if hasattr(self, "write_problem_logs") else self.problem_logging_enabled
            ),
            "proxy_enabled": (
                bool(self.proxy_enabled.get()) if hasattr(self, "proxy_enabled") else self.settings.get("proxy_enabled", False)
            ),
            "proxy_url": (
                str(self.proxy_url.get()).strip() if hasattr(self, "proxy_url") else self.settings.get("proxy_url", "")
            ),
            "merge_audio": self.merge_audio.get(),
            "split_hours": max(0, min(int(split_hours), MAX_SPLIT_HOURS)),
            "urls": []
        })
        self.save_settings()


    def update_main_progress(self, current: int) -> None:
        if getattr(self, "_dashboard_session", None) is not None:
            return  # The existing main-thread poll reads completed_files directly.

        def _update():
            total = self.total_files.value()
            if total > 0:
                self.main_progress['value'] = current
                p = int((current / total) * 100)
                self.progress_percent.config(text=f"{p}%")
        self.root.after(0, _update)


    def update_progress(self) -> None:
        current = self.completed_files.increment(1)
        self.update_main_progress(current)


    def cancel_download(self) -> None:
        if getattr(self, "_closing_download_window", False):
            return
        self.cancel_flag.set()
        dashboard = getattr(self, "_dashboard_session", None)
        if dashboard is not None:
            dashboard.phase("Останавливаю обработку…")
        stopped = self.terminate_active_processes()
        if stopped:
            self.log(f"🛑 Остановлено активных процессов: {stopped}", "WARNING")
        self.log("🛑 Отмена загрузки...", "WARNING")
        self.confirm_queue_pause()


    def finish_download(self) -> None:
        if self._completion_closed:
            return
        elapsed = (time.time() - self.download_start_time
                   if self.download_start_time else 0)
        # Worker не вызывает Tk, включая root.after(). Очередь читает главный поток.
        self._completion_queue.put((getattr(self, "download_outcome", "failed"), elapsed))


    def _finish_download_ui(self, outcome=None, elapsed=None) -> None:
        if getattr(self, "_closing_download_window", False):
            return
        self.is_downloading = False
        self.set_save_path_controls_enabled(True)
        self.download_btn.config(state=tk.NORMAL)
        self.cancel_btn.config(state=tk.DISABLED)
        self._update_resume_button()
        if elapsed is None:
            elapsed = (time.time() - self.download_start_time
                       if self.download_start_time else 0)
        if outcome is None:
            outcome = getattr(self, "download_outcome", "failed")
        dashboard = getattr(self, "_dashboard_session", None)
        if dashboard is not None:
            dashboard.finish(outcome)
        message, level = {
            "completed": ("✅ Завершено", "SUCCESS"),
            "cancelled": ("🛑 Загрузка отменена", "WARNING"),
            "failed": ("❌ Завершено с ошибками; подробности в логе", "ERROR"),
        }.get(outcome, ("⚠️ Сессия завершена без подтверждённого результата", "WARNING"))
        self.log(f"{message}. Время: {self.format_duration(elapsed)}", level)
        self.show_completion_notification(outcome, elapsed)
        if outcome != "cancelled" and getattr(self,"settings",{}).get("completion_sound") is True:
            try:
                self.root.bell()
            except tk.TclError:
                pass
