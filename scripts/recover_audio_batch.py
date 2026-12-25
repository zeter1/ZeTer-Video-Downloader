"""Rebuild only the verified MP3s of an explicit archived queue, without downloads."""
import argparse
from datetime import datetime
import logging
from pathlib import Path
import shutil
import sys
import threading
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.app.profile_lock import hold_download_profile
from src.app.state import initialize_platform_state
from src.application import VideoDownloader
from src.core.download_temp import plain_download_path
from src.downloads.queue_state import read_batch, restore_media_receipt, STARTED_QUEUES_FOLDER


def report(message, level="INFO", *args, **kwargs):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [{level}] {message}", flush=True)


def run(args):
    with hold_download_profile(ROOT):
        queue = args.queue.absolute()
        archive = ROOT / "История скачиваний" / STARTED_QUEUES_FOLDER
        if queue.parent != archive or not plain_download_path(queue):
            raise ValueError("Expected an original queue in the program archive")
        batch = read_batch(queue)
        if batch.get("output_mode") == "audio":
            raise ValueError("This repair is for a video/audio queue")
        directory = Path(batch["directory"])
        audio_dir = directory / "Аудио"
        if not plain_download_path(audio_dir, directory=True):
            raise ValueError("Unsafe audio folder")
        paths = []
        for url in batch["urls"]:
            video = batch.get("video_files", {}).get(url)
            if video is None:
                continue
            if not restore_media_receipt(directory / "Видео", video):
                raise ValueError("A confirmed MP4 has changed: " + video[0])
            audio = batch.get("audio_files", {}).get(video[0])
            path = restore_media_receipt(audio_dir, audio) if audio else None
            if not path:
                raise ValueError("A confirmed MP3 is missing or changed: " + video[0])
            paths.append(path)
        if len(paths) != args.expected_count or len(set(paths)) != len(paths):
            raise ValueError("Unexpected count or duplicate MP3 inputs")
        lines = ["ffconcat version 1.0"]
        for path in paths:
            escaped = Path(path).absolute().as_posix().replace("'", r"'\''")
            lines.append(f"file '{escaped}'")
        if not plain_download_path(args.manifest) or args.manifest.read_text(encoding="utf-8").splitlines() != lines:
            raise ValueError("Saved FFmpeg order does not match queue receipts")
        options = batch["audio_options"]
        if not options.get("merge_audio") or not options.get("split_hours"):
            raise ValueError("Queue does not request split/merge")
        report(f"INPUTS={len(paths)} QUEUE={len(batch['urls'])} QUALITY={options['audio_quality']} SPLIT_HOURS={options['split_hours']}")
        report("Original FFmpeg playlist and every media receipt match.")
        if args.dry_run:
            return

        backup = ROOT / ".verification-temp" / ("queue-recovery-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        backup.mkdir(parents=True)
        shutil.copy2(queue, backup / queue.name)
        report(f"Queue backup: {backup}")

        app = VideoDownloader.__new__(VideoDownloader)
        initialize_platform_state(app)
        app.settings = options
        app.cancel_flag = threading.Event()
        app.file_lock = threading.Lock()
        app.process_lock = threading.Lock()
        app.active_processes = {}
        app._batch_lock = threading.Lock()
        app._batch_path = queue
        app._batch = batch
        app._batch_audio_decodes = (audio_dir.absolute(), {})
        app.log = report
        app.record_problem = report
        app.file_logger = logging.getLogger("audio_recovery")
        if not app.has_batch_merge_result(paths):
            if batch.get("merge_receipt"):
                raise ValueError("Existing receipt is incomplete or does not match; manual review required")
            app.merge_audio_files(paths, str(directory), app.sanitize_filename(directory.name))
        if not app.has_batch_merge_result(paths):
            raise RuntimeError("Published outputs were not confirmed by queue receipts")
        persisted = read_batch(queue)
        if persisted["status"] != batch["status"]:
            raise RuntimeError("Queue status unexpectedly changed")
        receipt = persisted["merge_receipt"]
        for _, _, item in receipt["outputs"]:
            report(f"VERIFIED_OUTPUT: {item[0]}")
        report(f"RECOVERY_COMPLETE: {len(receipt['outputs'])} parts; queue status unchanged.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-count", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        run(args)
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
