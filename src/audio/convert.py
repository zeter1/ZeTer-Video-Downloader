"""Конвертация скачанных видео в аудио.

Автоматически выделено из прежнего модуля audio_processing.py без изменения тел методов.
"""

from typing import Dict
from typing import List
from pathlib import Path
from typing import Set
import subprocess

from src.core.constants import AUDIO_DURATION_TOLERANCE_SEC, CONVERT_TIMEOUT_SEC, LOG_CATEGORY_DOWNLOAD_FAILED
from src.core.errors import CommandCancelledError
from src.core.session_settings import session_setting
from src.core.download_temp import TITLE_METADATA, owned_resume_directory, resume_media_title, plain_download_path
from src.downloads.queue_state import media_fingerprint
from src.core.media_titles import original_download_title, safe_title_stem


def _owned_audio_source(path, audio_dir):
    return (path.absolute().parent.parent == audio_dir.absolute() / "_temp_downloads"
            and owned_resume_directory(path.parent) and plain_download_path(path)
            and resume_media_title(path, path.parent) != path.name)


def _release_audio_source(app, source, fingerprint, audio_dir, url, output):
    """Remove only this transfer after a verified MP3 was published and recorded."""
    try:
        batch = getattr(app, "_batch", None)
        if (not batch or app.cancel_flag.is_set()
                or app.batch_audio_outputs_for_url(batch, url) != str(output)):
            return
        with app.file_lock:
            if (_owned_audio_source(source, audio_dir) and media_fingerprint(source) == fingerprint
                    and not app.cancel_flag.is_set()):
                source.unlink()
                if not any(resume_media_title(item, source.parent) != item.name
                           for item in source.parent.iterdir()):
                    title_file = source.parent / TITLE_METADATA
                    if plain_download_path(title_file):
                        title_file.unlink()
    except OSError as error:
        app.record_problem("Временная дорожка сохранена после создания MP3", "WARNING",
                           "audio_source_cleanup_failed", {"audio_file": str(output)}, error)



class AudioConvertMixin:
    def convert_videos_to_audio(self, video_paths: List[str], audio_dir: Path, *,
                                streaming=False, audio_url=None, quality=None) -> List[str]:
        if audio_url and len(video_paths) != 1:
            raise ValueError("Ожидалась одна аудиодорожка")
        dashboard = getattr(self, "_dashboard_session", None)
        video_files: List[Path] = []
        seen: Set[Path] = set()
        for video_path in video_paths:
            path = Path(video_path)
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            if resolved in seen:
                continue
            if (_owned_audio_source(path, audio_dir) if audio_url
                    else path.exists() and self.is_supported_video_file(path)):
                video_files.append(path)
                seen.add(resolved)

        ledger = getattr(dashboard, "telemetry", None)
        if ledger is not None:
            ledger.disk()
            if not streaming:
                ledger.begin("convert", len(video_files))
        if not video_files:
            if ledger is not None and not streaming:
                ledger.end("convert", "skipped")
            self.log("⚠️ Нет видео текущей сессии для конвертации", "WARNING")
            return []

        self.log(f"🎵 КОНВЕРТАЦИЯ {len(video_files)} ВИДЕО ТЕКУЩЕЙ СЕССИИ", "INFO")
        converted: List[str] = []
        failed_conversions: List[Dict] = []
        audio_quality_setting = quality or session_setting(self, "audio_quality")

        for idx, video_file in enumerate(video_files, 1):
            if self.cancel_flag.is_set():
                self.log("🛑 Конвертация отменена", "WARNING")
                break
            if dashboard is not None:
                dashboard.audio(video_file, "audio")
                dashboard.operation("Подготовка MP3", f"{idx} из {len(video_files)} · {video_file.name}",
                                    video=video_file)
            audio_dir.mkdir(parents=True, exist_ok=True)
            # Equal names/durations do not establish that an MP3 belongs to this video.
            fingerprint = media_fingerprint(video_file) if audio_url else None
            full_title = original_download_title(video_file) if audio_url else None
            name = (safe_title_stem(full_title) if full_title is not None else
                    Path(resume_media_title(video_file, video_file.parent)).stem if audio_url else video_file.stem)
            audio_file = self.make_unique_media_path(audio_dir / f"{name}.mp3")
            if full_title is not None:
                self.log(f"Исходное название: {full_title!r}; имя файла: {audio_file.name}", "INFO")

            source_duration = (self.get_decoded_audio_duration(video_file) if audio_url
                               else self.get_media_duration(str(video_file)))
            if audio_url and not source_duration:
                raise RuntimeError("Не удалось повторно подтвердить аудиодорожку")
            if ledger is not None:
                ledger.video_duration(video_file, source_duration)
            self.log(
                f"[{idx}/{len(video_files)}] 🔄 {video_file.name} "
                f"(длительность видео: {self.format_duration(source_duration)})",
                "INFO"
            )

            temp_audio_file = self._conversion_temp_path(audio_file)
            temp_audio_file = self.make_unique_media_path(temp_audio_file)

            audio_filter = "aresample=async=1:first_pts=0"
            cmd = [
                "ffmpeg", "-nostdin", "-y", "-v", "error", "-xerror",
                "-err_detect", "explode", "-abort_on", "empty_output_stream",
                "-i", str(video_file),
                "-map", "0:a:0", "-vn",
            ]
            if audio_url:
                cmd.extend(["-af", "asetpts=N/SR/TB"])
            elif source_duration > 0:
                audio_filter += ",apad"
                cmd.extend(["-af", audio_filter, "-t", f"{source_duration:.3f}"])
            else:
                cmd.extend(["-af", audio_filter])
            cmd.extend(["-acodec", "libmp3lame"])
            if audio_quality_setting == "VBR-0 (лучшее)":
                cmd.extend(["-q:a", "0"])
            else:
                cmd.extend(["-b:a", audio_quality_setting])
            cmd.extend(["-ar", "48000", "-ac", "2", str(temp_audio_file)])

            converted_before = len(converted)
            failures_before = len(failed_conversions)
            no_audio_stream = False
            try:
                if not audio_url and not self.validate_video_packets(video_file):
                    reason = "FFmpeg не смог полностью прочитать исходное видео и аудио"
                    self.log(f"[{idx}/{len(video_files)}] ❌ {video_file.name}: {reason}", "ERROR")
                    failed_conversions.append({
                        "video_file": str(video_file),
                        "audio_file": str(audio_file),
                        "reason": reason,
                        "source_duration": source_duration,
                        "invalid_video": True,
                    })
                    continue
                audio_presence = self.probe_audio_stream_presence(str(video_file))
                if audio_presence is not True:
                    no_audio_stream = audio_presence is False
                    reason = ("Аудиодорожка не обнаружена" if no_audio_stream
                              else "Не удалось проверить аудиодорожку")
                    self.log(f"[{idx}/{len(video_files)}] ❌ {reason}: {video_file.name}", "ERROR")
                    failed_conversions.append({
                        "video_file": str(video_file),
                        "audio_file": str(audio_file),
                        "reason": reason,
                        "source_duration": source_duration,
                    })
                    if no_audio_stream:
                        self.record_problem(
                            "Конвертация невозможна: аудиодорожка не обнаружена",
                            "ERROR", "convert_video_to_audio_no_stream", failed_conversions[-1],
                        )
                    continue
                saved = None if audio_url else self.existing_batch_audio(video_file, audio_dir)
                if saved:
                    converted.append(saved)
                    continue
                if dashboard is not None:
                    dashboard.operation("Конвертация в MP3", f"{idx} из {len(video_files)} · {video_file.name}",
                                        duration=max(0, source_duration), video=video_file, output=audio_file.name)
                r = self.run_command(
                    cmd, CONVERT_TIMEOUT_SEC, "convert_video_to_audio",
                    {
                        "video_file": str(video_file),
                        "audio_file": str(audio_file),
                        "temp_audio_file": str(temp_audio_file),
                        "audio_quality": audio_quality_setting,
                        "source_duration": source_duration,
                        "duration_tolerance_sec": AUDIO_DURATION_TOLERANCE_SEC,
                    }
                )
                # Demuxers can report a read error and still return zero after
                # apad fills the remaining timeline. At loglevel error, stderr
                # must be empty before we can accept a padded MP3.
                ffmpeg_error = r.returncode != 0 or bool((r.stderr or "").strip())
                if dashboard is not None:
                    dashboard.operation("Проверка MP3", f"{idx} из {len(video_files)} · {video_file.name}",
                                        video=video_file)
                ok, reason, src_dur, out_dur = self.validate_converted_audio(
                    video_file, temp_audio_file, source_duration=source_duration
                )
                if ffmpeg_error:
                    reason = "FFmpeg сообщил об ошибке чтения или конвертации аудио"
                if not ffmpeg_error and ok:
                    with self.file_lock:
                        audio_file = self.make_unique_media_path(audio_file)
                        if self.cancel_flag.is_set():
                            raise CommandCancelledError("Запись MP3 отменена")
                        if audio_url:
                            if media_fingerprint(video_file) != fingerprint:
                                raise OSError("Аудиодорожка изменилась во время конвертации")
                            self.prepare_media_receipt("audio_only_files", audio_url, temp_audio_file, audio_file)
                        else:
                            self.prepare_media_receipt("audio_files", video_file.name, temp_audio_file, audio_file)
                        if self.cancel_flag.is_set():
                            raise CommandCancelledError("Запись MP3 отменена")
                        temp_audio_file.rename(audio_file)
                    sz  = audio_file.stat().st_size / (1024 * 1024)
                    self.log(
                        f"[{idx}/{len(video_files)}] ✅ {audio_file.name} "
                        f"({sz:.1f} MB) | видео {self.format_duration(src_dur)}, "
                        f"mp3 {self.format_duration(out_dur)} | {reason}",
                        "SUCCESS"
                    )
                    converted.append(str(audio_file))
                    if audio_url:
                        self.remember_mode_result(audio_url, "audio")
                        self.record_download_recovery(audio_url, audio_file)
                        _release_audio_source(self, video_file, fingerprint, audio_dir, audio_url, audio_file)
                    else:
                        batch = getattr(self, "_batch", None) or {}
                        for url, receipt in batch.get("video_files", {}).items():
                            if receipt[0] == video_file.name:
                                self.remember_mode_result(url, "audio")
                                break
                else:
                    err = self._diagnostic_stderr_excerpt(r.stderr) or reason
                    partial_audio = self.move_audio_to_manual_processing(
                        temp_audio_file, "ffmpeg_failed_or_audio_validation_failed"
                    )
                    normalized_returncode = self._normalized_process_returncode(
                        r.returncode
                    )
                    self.log(
                        f"[{idx}/{len(video_files)}] ❌ Ошибка/потеря при конвертации: "
                        f"{video_file.name} | {reason} | {err[-500:]}",
                        "ERROR"
                    )
                    failed_conversions.append({
                        "video_file": str(video_file),
                        "audio_file": str(audio_file),
                        "partial_audio_file": str(partial_audio) if partial_audio else None,
                        "reason": reason,
                        "source_duration": src_dur,
                        "audio_duration": out_dur,
                        "ffmpeg_returncode": normalized_returncode,
                        "ffmpeg_returncode_raw": r.returncode,
                        "ffmpeg_stderr_excerpt": err,
                    })
                    self.record_problem(
                        "Конвертация завершилась ошибкой или mp3 короче исходника",
                        "ERROR", "convert_video_to_audio_failed_validation",
                        failed_conversions[-1],
                        command=cmd, stdout=r.stdout, stderr=r.stderr
                    )
            except subprocess.TimeoutExpired:
                reason = f"таймаут >{CONVERT_TIMEOUT_SEC // 60} мин"
                partial_audio = self.move_audio_to_manual_processing(
                    temp_audio_file, "ffmpeg_conversion_timeout"
                )
                self.log(
                    f"[{idx}/{len(video_files)}] ⏰ Таймаут конвертации: {video_file.name}",
                    "ERROR"
                )
                failed_conversions.append({
                    "video_file": str(video_file),
                    "audio_file": str(audio_file),
                    "partial_audio_file": str(partial_audio) if partial_audio else None,
                    "reason": reason,
                    "source_duration": source_duration,
                })
                self.record_problem(
                    "Таймаут конвертации видео в аудио",
                    "ERROR", "convert_video_to_audio_timeout",
                    failed_conversions[-1]
                )
            except CommandCancelledError:
                self.move_audio_to_manual_processing(
                    temp_audio_file, "conversion_cancelled"
                )
                self.log("🛑 Конвертация остановлена пользователем", "WARNING")
                break
            except KeyboardInterrupt:
                self.move_audio_to_manual_processing(
                    temp_audio_file, "conversion_keyboard_interrupt"
                )
                break
            except Exception as e:
                partial_audio = self.move_audio_to_manual_processing(
                    temp_audio_file, "conversion_exception"
                )
                self.log(f"[{idx}/{len(video_files)}] ❌ {str(e)}", "ERROR")
                failed_conversions.append({
                    "video_file": str(video_file),
                    "audio_file": str(audio_file),
                    "partial_audio_file": str(partial_audio) if partial_audio else None,
                    "reason": str(e),
                    "source_duration": source_duration,
                })
                self.record_problem(
                    "Непредвиденная ошибка при конвертации видео в аудио",
                    "ERROR", "convert_video_to_audio_exception",
                    failed_conversions[-1], e
                )
            finally:
                if dashboard is not None:
                    status = ("done" if len(converted) > converted_before else
                              ("cancelled" if audio_url else "video") if self.cancel_flag.is_set() else
                              "audio_missing" if no_audio_stream else "audio_error")
                    reason = (failed_conversions[-1]["reason"] if len(failed_conversions) > failures_before else "")
                    dashboard.audio(video_file, status, converted[-1] if status == "done" else None, reason=reason)
                if ledger is not None and not streaming:
                    ledger.advance("convert", len(converted)+len(failed_conversions), len(failed_conversions))

        if ledger is not None and not streaming and not self.cancel_flag.is_set():
            ledger.end("convert", "partial" if failed_conversions or len(converted)<len(video_files) else "done")
        if self.cancel_flag.is_set():
            self.log(
                f"🛑 Конвертация прервана: готово {len(converted)}/{len(video_files)}",
                "WARNING"
            )
        elif failed_conversions:
            self.log(
                f"❌ Конвертация завершена с проблемами: "
                f"готово {len(converted)}/{len(video_files)}, ошибок {len(failed_conversions)}",
                "ERROR"
            )
            for item in failed_conversions:
                original_video = item["video_file"]
                item["original_video_file"] = original_video
                if not item.get("invalid_video"):
                    continue
                if dashboard is not None:
                    dashboard.forget_video(original_video)
                manual_video = self.move_video_to_manual_processing(
                    original_video, str(item.get("reason", "conversion_failed"))
                )
                item["video_file"] = manual_video
                if manual_video != original_video:
                    item["manual_processing_video"] = manual_video

            failed_conversion_file = self.save_failed_conversions_session(failed_conversions)
            failed_location = (failed_conversion_file.name if failed_conversion_file
                               else "Обработать вручную")
            self.log(
                f"⚠️ Часть MP3 не создана. Проверенные видео сохранены в исходной папке. "
                f"Подробности в «Обработать вручную»: {failed_location}",
                "WARNING"
            )
            self.log(
                f"📁 Открыть папку Обработать вручную: {self.manual_processing_dir}",
                "MANUAL_FOLDER_LINK",
                category=LOG_CATEGORY_DOWNLOAD_FAILED,
            )
            self.record_problem(
                "Итог конвертации: часть видео не сконвертировалась или потеряла длительность",
                "ERROR", "convert_videos_to_audio_summary",
                {
                    "converted_count": len(converted),
                    "total_video_count": len(video_files),
                    "failed_conversions": failed_conversions,
                }
            )
        else:
            self.log(
                f"🎵 Конвертация завершена и проверена: {len(converted)}/{len(video_files)}",
                "SUCCESS"
            )
        return converted
