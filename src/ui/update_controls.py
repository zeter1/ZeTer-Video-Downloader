"""Tkinter update controls. All HTTP and file I/O happens on worker threads."""
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

from src.core.app_updates import (
    RELEASES_PAGE, check_for_update, download_verified, installed_build_tag,
    start_verified_replacement,
)


from src.core.ytdlp_update import check_latest, stage_release, publish_stage, discard_stage


class UpdateControlsMixin:
    def _update_worker(self, task, finished):
        """Poll a queue on the Tk thread instead of calling Tk from a worker."""
        if getattr(self, "_updater_busy", False):
            return
        self._updater_busy = True
        results = queue.Queue(maxsize=1)

        def execute():
            try:
                results.put((True, task()))
            except Exception as exc:
                results.put((False, exc))

        threading.Thread(target=execute, daemon=True, name="app-update-worker").start()

        def poll():
            try:
                success, value = results.get_nowait()
            except queue.Empty:
                self.root.after(200, poll)
                return
            self._updater_busy = False
            finished(success, value)

        self.root.after(200, poll)

    def check_app_updates(self, automatic=False):
        if automatic and not self.settings.get("auto_check_updates", True):
            return
        tag = installed_build_tag()
        if not tag:
            if not automatic:
                messagebox.showinfo(
                    "Обновления", "Эта копия не содержит идентификатор официальной сборки. "
                    "Автоматическая замена отключена. Откройте GitHub Releases для установки."
                )
                webbrowser.open(RELEASES_PAGE)
            return

        def finished(success, value):
            if not success:
                self.file_logger.warning("Update check failed: %s", value)
                if not automatic:
                    messagebox.showwarning("Обновления", f"Не удалось проверить обновления: {value}")
                return
            status, release = value
            if status == "available" and release:
                if messagebox.askyesno(
                    "Новая версия доступна",
                    f"Установлена: {tag}\nДоступна: {release['tag']}\n\n"
                    "Скачать проверенный EXE и установить после закрытия программы?"
                ):
                    self._download_app_update(release)
            elif not automatic:
                if status == "current":
                    messagebox.showinfo("Обновления", f"Установлена актуальная сборка {tag}.")
                else:
                    messagebox.showinfo(
                        "Обновления", "Невозможно надёжно сравнить сборки. "
                        "Откройте страницу релизов для ручной установки."
                    )
                    webbrowser.open(RELEASES_PAGE)

        self._update_worker(lambda: check_for_update(tag), finished)

    def _download_app_update(self, release):
        if self.is_downloading:
            messagebox.showwarning(
                "Обновление", "Дождитесь завершения скачивания видео, затем повторите обновление."
            )
            return
        self.log(f"⬇️ Загрузка обновления {release['tag']} и проверка SHA-256...", "INFO")
        folder = self.app_dir / "Обновления" / release["tag"]

        def finished(success, result):
            if not success:
                self.file_logger.warning("Update download failed: %s", result)
                messagebox.showerror("Обновление", f"Не удалось скачать/проверить обновление: {result}")
                return
            if self.is_downloading:
                messagebox.showwarning(
                    "Обновление", "Обновление проверено, но идёт загрузка видео. "
                    "Повторите проверку после завершения задачи."
                )
                return
            if messagebox.askyesno(
                "Установка обновления",
                "EXE скачан, SHA-256 совпал. Закрыть программу и установить "
                f"{release['tag']}? Настройки, логи и скачанные файлы сохранятся."
            ):
                try:
                    start_verified_replacement(result, sys.executable, release["digest"])
                except Exception as exc:
                    self.file_logger.exception("Unable to launch application updater")
                    messagebox.showerror("Обновление", f"Не удалось запустить установку: {exc}")
                    return
                self.on_closing()

        self._update_worker(lambda: download_verified(release, folder), finished)


    def _ytdlp_worker(self, task, finished):
        """Independent worker; all Tk operations stay on the Tk thread."""
        if getattr(self, "_ytdlp_busy", False):
            return False
        self._ytdlp_busy = True
        results = queue.Queue(maxsize=1)

        def execute():
            try:
                value = task()
                results.put((True, value))
            except Exception as exc:
                results.put((False, exc))

        def poll():
            try:
                success, value = results.get_nowait()
            except queue.Empty:
                self.root.after(200, poll)
                return
            self._ytdlp_busy = False
            finished(success, value)

        threading.Thread(target=execute, daemon=True, name="ytdlp-update-worker").start()
        self.root.after(200, poll)
        return True

    def check_ytdlp_updates(self, automatic=True):
        """Check release metadata only; never fetch an executable without consent."""
        if getattr(self, "_closing_download_window", False):
            return
        if automatic and not self.settings.get("auto_check_updates", True):
            return
        if (getattr(self, "_ytdlp_offer", None) is not None
                or getattr(self, "_ytdlp_pending_release", None) is not None):
            return

        def finished(success, value):
            if not success:
                self.file_logger.warning("yt-dlp update check failed: %s", value)
                if not automatic:
                    messagebox.showwarning("Обновление yt-dlp", "Не удалось проверить обновление.")
                return
            if getattr(self, "_closing_download_window", False):
                return
            current, release = value
            if release:
                self._offer_ytdlp_update(current, release)
            elif not automatic:
                messagebox.showinfo("Обновление yt-dlp", f"Установлена актуальная версия: {current}")

        self._ytdlp_worker(lambda: check_latest(self.app_dir), finished)

    def _offer_ytdlp_update(self, current, release):
        if getattr(self, "_ytdlp_offer", None) is not None:
            return
        dialog = tk.Toplevel(self.root)
        self._ytdlp_offer = dialog
        dialog.title("Доступно обновление yt-dlp")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        panel = ttk.Frame(dialog, padding=22)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Вышла новая версия yt-dlp",
                  font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(0, 10))
        ttk.Label(panel, text=f"Установлена: {current or 'не определена'}").pack(anchor="w")
        ttk.Label(panel, text=f"Доступна: {release['version']}").pack(anchor="w")
        ttk.Label(panel, text="Обновление загрузится в фоне после завершения текущей очереди.\n"
                  "Скачанные файлы и настройки останутся без изменений.",
                  wraplength=410, justify="left").pack(anchor="w", pady=12)
        buttons = ttk.Frame(panel)
        buttons.pack(anchor="e")

        def close():
            self._ytdlp_offer = None
            dialog.destroy()

        def accept():
            close()
            self._ytdlp_pending_release = release
            self._start_confirmed_ytdlp_update()

        ttk.Button(buttons, text="Позже", command=close).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Обновить", command=accept).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", close)

    def _start_confirmed_ytdlp_update(self):
        release = getattr(self, "_ytdlp_pending_release", None)
        if not release or getattr(self, "_closing_download_window", False):
            return
        if self.is_downloading or getattr(self, "_ytdlp_busy", False):
            self.root.after(1500, self._start_confirmed_ytdlp_update)
            return
        self.log(f"Обновление yt-dlp до {release['version']}: скачивание и проверка SHA-256.", "INFO")

        def finished(success, value):
            if not success:
                self._ytdlp_pending_release = None
                self.file_logger.warning("yt-dlp update failed: %s", value)
                self.log("Не удалось обновить yt-dlp. Текущая версия сохранена.", "WARNING")
                return

            def activate():
                if getattr(self, "_closing_download_window", False):
                    discard_stage(value)
                    self._ytdlp_pending_release = None
                    return
                if self.is_downloading:
                    self.root.after(1500, activate)
                    return
                try:
                    path = publish_stage(value, self.app_dir)
                    self.problem_log_environment_snapshot = None
                    if "yt-dlp" in getattr(self, "missing_deps", []):
                        self.missing_deps.remove("yt-dlp")
                    if "yt-dlp" in getattr(self, "missing_pip_packages", []):
                        self.missing_pip_packages.remove("yt-dlp")
                    self.log(f"yt-dlp обновлён до {release['version']}.", "SUCCESS")
                    self.file_logger.info("Activated managed yt-dlp: %s", path)
                except Exception as exc:
                    discard_stage(value)
                    self.file_logger.warning("yt-dlp activation failed: %s", exc)
                    self.log("Не удалось установить обновление yt-dlp.", "WARNING")
                finally:
                    self._ytdlp_pending_release = None

            activate()

        self._ytdlp_worker(lambda: stage_release(release, self.app_dir), finished)
