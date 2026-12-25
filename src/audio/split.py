"""Разбиение MP3 в отдельной рабочей папке с сохранением исходника при сбое."""
from pathlib import Path
import math
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack

from src.core.constants import SPLIT_TIMEOUT_SEC
from src.core.errors import CommandCancelledError
from src.core.session_settings import session_setting
from src.core.download_temp import plain_download_path
from src.app.profile_lock import hold_download_profile
from src.audio.long_audio import audio_job_timeout, part_input as _part_input, checkpoint_key, encode_checkpointed, cleanup_checkpoint


_MAX_SIMULTANEOUS_ENCODERS = 16
_WINDOWS_MAX_COMMAND_UNITS = 32767
_LONG_AUDIO_SECONDS = 2 * 3600


class DirectSplitFailed(RuntimeError):
    """The direct encoder did not produce a valid staged set. No publication began."""


def _split_command(source, parts, boundaries, quality_args, *, concat=False):
    labels = "".join(f"[in{i}]" for i in range(len(parts)))
    filters = [f"[0:a:0]asplit={len(parts)}{labels}"]
    outputs = []
    for i, (part, start, end) in enumerate(zip(parts, boundaries, boundaries[1:])):
        filters.append(f"[in{i}]atrim=start_sample={start}:end_sample={end},asetpts=N/SR/TB[out{i}]")
        outputs.extend(["-map", f"[out{i}]", "-c:a", "libmp3lame", *quality_args, str(part)])
    return ["ffmpeg", "-nostdin", "-n", "-v", "error", "-xerror", "-err_detect", "explode",
            *(["-f", "concat", "-safe", "0"] if concat else []),
            "-protocol_whitelist", "file" if concat else "file,pipe", "-i", str(source),
            "-filter_complex", ";".join(filters), "-abort_on", "empty_output_stream", *outputs]


class AudioSplitMixin:
    def split_audio_file(self, temp_file: Path, split_dir: Path,
                         folder_name: str, hours: int, *, audio_files=None, concat_samples=None,
                         concat_track_samples=None) -> None:
        seconds = float(hours) * 3600
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Интервал разбиения должен быть положительным")
        dashboard = getattr(self, "_dashboard_session", None)
        ledger = getattr(dashboard, "telemetry", None)
        direct = concat_samples is not None
        invalid = DirectSplitFailed if direct else RuntimeError
        if ledger is not None and not direct:
            ledger.begin("split", 0)
        if dashboard is not None:
            dashboard.operation("Подготовка разбивки аудио", f"Интервал: {hours} ч")
        if direct:
            sample_rate = 48000
            source_samples = concat_samples
        else:
            source_duration = self.get_decoded_audio_duration(temp_file)
            sample_rate = self.get_audio_sample_rate(temp_file)
            if source_duration is None or sample_rate <= 0:
                raise RuntimeError("Не удалось декодировать исходный MP3")
            source_samples = round(source_duration * sample_rate)
        interval_samples = round(seconds * sample_rate)
        if interval_samples <= 0:
            raise ValueError("Интервал разбиения короче одного аудиосэмпла")
        # Keep a tail shorter than 0.1 seconds in the preceding part.
        last_cut = source_samples - max(1, round(sample_rate / 10))
        boundaries = [0, *range(interval_samples, last_cut + 1, interval_samples), source_samples]
        split_dir.mkdir(parents=True, exist_ok=True)
        checkpoint = (direct and concat_track_samples is not None and audio_files is not None
                      and source_samples / sample_rate >= _LONG_AUDIO_SECONDS)
        key = None
        if checkpoint:
            if (len(audio_files) != len(concat_track_samples)
                    or any(n <= 0 for n in concat_track_samples)
                    or sum(concat_track_samples) != source_samples):
                raise ValueError("Invalid concat sample plan")
            key = checkpoint_key(audio_files, concat_track_samples, boundaries,
                                 session_setting(self, "audio_quality"), folder_name)
            work_dir = split_dir / (".split_resume_" + key)
        else:
            work_dir = Path(tempfile.mkdtemp(prefix=".split_", dir=split_dir))
        locks = ExitStack()
        parts = [work_dir / f"part_{i:03d}.mp3" for i in range(len(boundaries) - 1)]
        succeeded = False
        if ledger is not None:
            ledger.set_total("split", len(parts))
        try:
            if checkpoint:
                # The lock is outside the checkpoint directory: successful
                # cleanup cannot invalidate a lock held by another process.
                if not plain_download_path(split_dir, directory=True):
                    raise OSError("Unsafe split directory")
                lock_file = split_dir / ".download_profile.lock"
                if (lock_file.exists() or lock_file.is_symlink()) and not plain_download_path(lock_file):
                    raise OSError("Unsafe audio lock file")
                locks.enter_context(hold_download_profile(split_dir))
                owner = work_dir / ".zvd-audio-checkpoint"
                try:
                    work_dir.mkdir()
                except FileExistsError:
                    if (not plain_download_path(work_dir, directory=True)
                            or not plain_download_path(owner)
                            or owner.read_bytes() != key.encode("ascii")):
                        raise OSError("Unrecognized checkpoint directory")
                else:
                    with owner.open("xb") as marker:
                        marker.write(key.encode("ascii"))
            if self.cancel_flag.is_set():
                raise CommandCancelledError("Разбиение отменено перед сохранением")
            if len(parts) == 1 and not direct:
                shutil.copyfile(temp_file, parts[0])
            else:
                if dashboard is not None:
                    dashboard.phase("Объединение и разбивка MP3" if direct else "Разбивка аудио на части")
                # Each cut gets its own encoder and gapless metadata. MP3 packets
                # copied across a cut can still depend on the previous part.
                quality = session_setting(self, "audio_quality")
                quality_args = ["-q:a", "0"] if quality == "VBR-0 (лучшее)" else ["-b:a", quality]
                context = {"temp_file": str(temp_file), "split_dir": str(work_dir), "hours": hours, "direct_concat": direct}
                if checkpoint:
                    encode_checkpointed(self, work_dir, audio_files, concat_track_samples, boundaries,
                                        parts, quality_args, context, dashboard, ledger, _split_command,
                                        SPLIT_TIMEOUT_SEC, DirectSplitFailed)
                offset = len(parts) if checkpoint else 0
                while offset < len(parts):
                    if self.cancel_flag.is_set():
                        raise CommandCancelledError("Разбиение отменено")
                    count = min(_MAX_SIMULTANEOUS_ENCODERS, len(parts) - offset)
                    while True:
                        stop = offset + count
                        cmd = _split_command(temp_file, parts[offset:stop], boundaries[offset:stop + 1], quality_args, concat=direct)
                        if os.name != "nt" or (
                            len(subprocess.list2cmdline(cmd).encode("utf-16-le")) // 2 + 1 <= _WINDOWS_MAX_COMMAND_UNITS
                        ):
                            break
                        if count == 1:
                            raise RuntimeError("Пути к MP3 превышают длину команды Windows")
                        count //= 2
                    if dashboard is not None:
                        dashboard.operation("Объединение и разбивка MP3" if direct else "Разбивка аудио на части",
                                            f"Части {offset + 1}–{stop} из {len(parts)} · "
                                            f"готово: {offset}")
                    work_seconds = source_samples / sample_rate
                    result = self.run_command(cmd, audio_job_timeout(work_seconds, SPLIT_TIMEOUT_SEC),
                                              "split_audio_file", {**context, "audio_work_sec": work_seconds,
                                                                  "progress_paths": [str(p) for p in parts[offset:stop]],
                                                                  "audio_leadin_sec": boundaries[offset] / sample_rate})
                    if result.returncode != 0 or (result.stderr or "").strip():
                        raise invalid(f"Ошибка FFmpeg при разбиении: {(result.stderr or '')[-500:]}")
                    offset = stop
                    if ledger is not None:
                        ledger.advance("split", offset)

            if ledger is not None and not direct:
                ledger.end("split")
                ledger.begin("publish", len(parts))
            for index, (part, start, end) in enumerate(zip(parts, boundaries, boundaries[1:]), 1):
                if self.cancel_flag.is_set():
                    raise CommandCancelledError("Проверка частей MP3 отменена")
                if dashboard is not None:
                    dashboard.operation("Проверка частей MP3", f"Часть {index} из {len(parts)}")
                duration = self.get_decoded_audio_duration(part) if part.is_file() else None
                if (duration is None or round(duration * sample_rate) != end - start
                        or (direct and self.get_audio_sample_rate(part) != sample_rate)):
                    raise invalid(f"Часть MP3 не прошла проверку декодирования: {part.name}")
                if ledger is not None and not direct:
                    ledger.advance("publish", index)
            if direct and ledger is not None:
                ledger.end("merge")
                ledger.begin("split", len(parts))
                ledger.end("split")
                ledger.begin("publish", len(parts))
            if self.cancel_flag.is_set():
                raise CommandCancelledError("Разбиение отменено перед сохранением")
            if dashboard is not None:
                dashboard.operation("Сохранение частей MP3", f"Всего частей: {len(parts)}")
            if checkpoint and key != checkpoint_key(audio_files, concat_track_samples, boundaries,
                                                    session_setting(self, "audio_quality"), folder_name):
                raise OSError("Audio inputs changed during processing")
            with self.file_lock:
                targets = [self.make_unique_media_path(split_dir / f"{folder_name}_Часть_{i:03d}.mp3")
                           for i in range(1, len(parts) + 1)]
                if audio_files is not None:
                    self.prepare_batch_merge_receipt(audio_files, list(zip(parts, targets)))
                if self.cancel_flag.is_set():
                    raise CommandCancelledError("Разбиение отменено перед сохранением")
                published = []
                try:
                    for part, target in zip(parts, targets):
                        part.rename(target)
                        published.append((part, target))
                except OSError:
                    for part, target in reversed(published):
                        try:
                            target.rename(part)
                        except OSError as rollback_error:
                            self.record_problem(
                                "Не удалось вернуть неполный набор частей в рабочую папку",
                                "ERROR", "split_publication_rollback_failed",
                                {"published_part": str(target), "recovery_dir": str(work_dir)},
                                rollback_error,
                            )
                    raise
            if ledger is not None:
                ledger.publication(targets, len(audio_files) if audio_files is not None else None)
                ledger.end("publish")
            succeeded = True
            self.log(f"✅ Создано {len(parts)} частей", "SUCCESS")
        finally:
            try:
                if succeeded:
                    if checkpoint:
                        # Preserve unrelated files even inside a checkpoint.
                        cleanup_checkpoint(work_dir, key)
                    else:
                        shutil.rmtree(work_dir, ignore_errors=True)
                else:
                    self.log(f"📁 Незавершённые части MP3 сохранены: {work_dir}", "WARNING")
            finally:
                locks.close()
