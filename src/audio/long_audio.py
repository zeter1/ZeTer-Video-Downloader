"""Checkpointed splitting of long homogeneous MP3 playlists."""
import hashlib
import json
import math
from pathlib import Path
import uuid
import os
import re

from src.core.download_temp import plain_download_path
from src.core.errors import CommandCancelledError


def audio_job_timeout(duration_seconds, minimum):
    """Finite wall-clock ceiling with headroom for long jobs."""
    if not math.isfinite(duration_seconds) or duration_seconds < 0:
        raise ValueError("Invalid audio duration")
    return max(minimum, math.ceil(duration_seconds / 12) + 300)


def part_input(track_samples, start, end):
    """Select overlapping tracks and translate sample bounds to local offsets."""
    offset = 0
    first = None
    local_start = 0
    for i, count in enumerate(track_samples):
        if first is None and start < offset + count:
            first, local_start = i, offset
        if first is not None and end <= offset + count:
            return first, i + 1, start - local_start, end - local_start
        offset += count
    raise ValueError("Invalid sample interval")


def fingerprint(path):
    path = Path(path)
    if not plain_download_path(path):
        raise OSError("Audio path is not a regular file")
    st = path.stat()
    return [st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino]


def checkpoint_key(paths, samples, boundaries, quality, folder):
    payload = [1, [[str(Path(p).absolute()), fingerprint(p)] for p in paths],
               samples, boundaries, quality, folder]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True).encode("ascii")).hexdigest()


def write_playlist(path, inputs):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("ffconcat version 1.0\n")
        for item in inputs:
            name = Path(item).absolute().as_posix()
            if "\r" in name or "\n" in name:
                raise ValueError("Invalid audio path")
            stream.write("file '" + name.replace("'", r"'\''") + "'\n")


def validated_part(app, path, samples, sample_rate):
    duration = app.get_decoded_audio_duration(path) if path.is_file() else None
    return (duration is not None and round(duration * sample_rate) == samples
            and app.get_audio_sample_rate(path) == sample_rate)


def cleanup_checkpoint(work, key):
    """Remove only our control files after successful publication."""
    owner = work / ".zvd-audio-checkpoint"
    try:
        if not plain_download_path(owner) or owner.read_bytes() != key.encode("ascii"):
            return
        for path in work.iterdir():
            if (plain_download_path(path) and re.fullmatch(
                    r"(?:verified_\d+\.json(?:\.[0-9a-f]{32}\.tmp)?|input_\d+_[0-9a-f]{32}\.txt)", path.name)):
                path.unlink()
        if list(work.iterdir()) == [owner]:
            owner.unlink()
            work.rmdir()
    except OSError:
        # Cleanup failure does not invalidate already published audio.
        pass


def encode_checkpointed(app, work, paths, track_samples, boundaries, parts, quality_args,
                        context, dashboard, ledger, build_command, timeout_floor, failure_type):
    for i, (part, start, end) in enumerate(zip(parts, boundaries, boundaries[1:])):
        if app.cancel_flag.is_set():
            raise CommandCancelledError("Разбиение аудио отменено")
        receipt = work / f"verified_{i:03d}.json"
        try:
            reusable = (plain_download_path(receipt) and
                        json.loads(receipt.read_text(encoding="utf-8")) == fingerprint(part))
        except (OSError, ValueError):
            reusable = False
        if not (reusable and validated_part(app, part, end - start, 48000)):
            if part.exists() or part.is_symlink():
                if not plain_download_path(part):
                    raise OSError("Unsafe staged MP3")
                part.rename(work / (part.name + ".incomplete-" + uuid.uuid4().hex))
            app.log(f"Обработка части MP3 {i + 1}/{len(parts)}", "INFO")
            first, stop, local_start, local_end = part_input(track_samples, start, end)
            playlist = work / f"input_{i:03d}_{uuid.uuid4().hex}.txt"
            write_playlist(playlist, paths[first:stop])
            cmd = build_command(playlist, [part], [local_start, local_end], quality_args, concat=True)
            if dashboard is not None:
                dashboard.operation("Объединение и разбивка MP3",
                                    f"Часть {i + 1} из {len(parts)}", duration=(end-start)/48000)
            work_seconds = sum(track_samples[first:stop]) / 48000
            result = app.run_command(cmd, audio_job_timeout(work_seconds, timeout_floor),
                                     "split_audio_file", {**context, "audio_work_sec": work_seconds,
                                                          "part": i + 1, "part_count": len(parts),
                                                          "progress_paths": [str(part)],
                                                          "audio_leadin_sec": local_start / 48000})
            if result.returncode != 0 or (result.stderr or "").strip():
                raise failure_type("FFmpeg: " + (result.stderr or "")[-500:])
            if not validated_part(app, part, end-start, 48000):
                raise failure_type("Часть не прошла проверку: " + part.name)
            temp = work / (receipt.name + "." + uuid.uuid4().hex + ".tmp")
            temp.write_text(json.dumps(fingerprint(part)), encoding="utf-8")
            os.replace(temp, receipt)
            app.log(f"Проверена часть MP3 {i + 1}/{len(parts)}", "SUCCESS")
        else:
            app.log(f"Восстановлена проверенная часть MP3 {i + 1}/{len(parts)}", "INFO")
        if ledger is not None:
            ledger.advance("split", i + 1)
