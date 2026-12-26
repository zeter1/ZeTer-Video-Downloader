"""Schedule bounded network work and one independent MP3 encoder per queue."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from src.core.constants import LOG_CATEGORY_DOWNLOAD_FAILED
from src.core.errors import CommandCancelledError
from src.core.session_settings import output_mode, session_setting
from src.downloads.youtube_queue_policy import queue_capabilities, retry_deferred_downloads


def _download(app, urls, shared, on_ready):
    videos, failed, problematic = shared
    dashboard = getattr(app, "_dashboard_session", None)
    policy = queue_capabilities(app)
    remaining = iter(enumerate(urls, len(getattr(app, "_resume_completed_urls", ()))))
    limit = min(2, max(1, app.max_concurrent))
    running = {}
    exhausted = False
    with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="download") as executor:
        while not app.cancel_flag.is_set():
            slots = policy.slots(app.max_concurrent)
            if slots != limit:
                limit = slots
                app.log(f"С учётом состояния сети одновременно загружаю до {limit} файлов", "INFO")
            while not exhausted and len(running) < limit and not app.cancel_flag.is_set():
                item = next(remaining, None)
                if item is None:
                    exhausted = True
                    break
                index, url = item
                if app.should_skip_downloaded(url):
                    if dashboard is not None:
                        dashboard.update(url, "skipped")
                    app.update_progress()
                    continue
                future = executor.submit(app.download_single_video_task, url, index, *shared)
                running[future] = url
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                url = running.pop(future)
                try:
                    path = future.result()
                except CommandCancelledError:
                    app.cancel_flag.set()
                except Exception as error:
                    if dashboard is not None:
                        dashboard.update(url, "failed")
                    if url not in failed.copy():
                        failed.append(url)
                    app.record_problem("Необработанная ошибка задачи скачивания", "ERROR",
                                       "download_worker_failed", {"url": url}, error)
                else:
                    if isinstance(path, (str, Path)) and not app.cancel_flag.is_set():
                        policy.transfer_completed(url)
                        on_ready(url, str(path))

    if not app.cancel_flag.is_set():
        retry_deferred_downloads(app, urls, videos, failed, problematic, on_ready=on_ready)


def _restored_videos(app, failed, dashboard):
    """Repair history only for MP4s already published before this session."""
    existing = {}
    for url, path in app.batch_existing_videos().items():
        if app.cancel_flag.is_set():
            break
        if not app.is_url_downloaded(url):
            valid, reason = app.validate_downloaded_video(path, url)
            if not valid:
                failed.append(url)
                manual = app.move_video_to_manual_processing(path, "recovered_video_validation_failed")
                if dashboard is not None:
                    dashboard.update(url, "failed")
                app.log(f"❌ Восстановленное видео не прошло проверку: {reason}", "ERROR",
                        category=LOG_CATEGORY_DOWNLOAD_FAILED)
                app.record_problem("Восстановленное видео не прошло проверку и не записано в историю",
                                   "ERROR", "recovered_video_validation_failed",
                                   {"url": url, "video_path": manual, "original_video_path": path, "reason": reason})
                continue
            if output_mode(app) == "video":
                if not app._change_active_batch(url=url):
                    raise OSError("Не удалось подтвердить восстановленное видео в журнале")
                app.remember_mode_result(url, "video")
            elif not app.save_download_log(url, if_missing=True):
                raise OSError("Не удалось восстановить запись о готовом видео в истории скачиваний")
        existing[url] = path
        if dashboard is not None:
            dashboard.update(url, "video", path)
    return existing


def process_queue(app, urls, shared, audio_dir):
    """Only the manager submits encode jobs. Merge follows queue order, never finish order."""
    dashboard = getattr(app, "_dashboard_session", None)
    ledger = getattr(dashboard, "telemetry", None)
    mode = output_mode(app)
    batch = getattr(app, "_batch", None) or {}
    order = batch.get("urls", urls)
    videos, failed, problematic = shared
    ready = {} if mode == "audio" else _restored_videos(app, failed, dashboard)
    saved = app.batch_audio_outputs(batch) if batch and mode == "audio" else {}
    if dashboard is not None:
        for url, path in saved.items():
            dashboard.ready_mp3(url, path)
    jobs = {}
    reused = {}
    # Reuse a pair only when both receipts still match. No FFmpeg or network
    # pass over old MP4s is needed to retry just the missing links.
    if mode == "both" and not app.cancel_flag.is_set():
        for url, path in ready.items():
            saved_audio = app.existing_batch_audio(Path(path), audio_dir)
            if saved_audio:
                reused[path] = [saved_audio]
                if dashboard is not None:
                    dashboard.audio(path, "done", saved_audio)
    completed = len(reused)
    errors = 0
    if ledger is not None and completed:
        ledger.begin("convert", len(order))
        ledger.advance("convert", completed)

    def encode(url, path, quality):
        nonlocal completed, errors
        if app.cancel_flag.is_set():
            return []
        if ledger is not None:
            ledger.begin("convert", len(order))
        try:
            result = app.convert_videos_to_audio([path], audio_dir, streaming=True, quality=quality,
                                                  audio_url=url if mode == "audio" else None)
        except CommandCancelledError:
            app.cancel_flag.set()
            return []
        except Exception as error:
            app.record_problem("Не удалось подготовить MP3", "ERROR", "background_conversion_failed",
                               {"video_file": path}, error)
            if dashboard is not None:
                dashboard.audio(path, "audio_error", reason="Не удалось подготовить MP3")
            result = []
        finally:
            if dashboard is not None:
                dashboard.finish_operation()
        completed += 1
        errors += not result
        if ledger is not None:
            ledger.advance("convert", completed, errors)
        return result

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mp3") as encoder:
        def on_ready(url, path):
            ready[url] = path
            if mode != "video" and path not in jobs and path not in reused and not app.cancel_flag.is_set():
                jobs[path] = encoder.submit(encode, url, path, session_setting(app, "audio_quality"))

        # The common local-only recovery path can process a single ordered list.
        if (urls or reused) and not app.cancel_flag.is_set():
            for url, path in list(ready.items()):
                on_ready(url, path)
        _download(app, urls, shared, on_ready)
        if app.cancel_flag.is_set():
            for job in jobs.values():
                job.cancel()
        elif ledger is not None:
            ledger.end("download", "partial" if failed.copy() or problematic.copy() else "done")
        ordered = [ready[url] for url in order if url in ready]
        sources = list(dict.fromkeys([*ordered, *videos.copy()]))
        if mode == "video":
            return ready, sources, []
        if dashboard is not None and sources and not jobs and not app.cancel_flag.is_set():
            dashboard.phase("Создание MP3")

    if mode == "both" and not jobs and not reused and not app.cancel_flag.is_set():
        return ready, sources, app.convert_videos_to_audio(sources, audio_dir)
    results = {path: job.result() for path, job in jobs.items() if not job.cancelled()}
    results.update(reused)
    if ledger is not None and not app.cancel_flag.is_set():
        ledger.set_total("convert", completed)
        ledger.end("convert", "partial" if errors else "done" if completed else "skipped")
    if mode == "audio":
        for url, path in ready.items():
            if not app.cancel_flag.is_set() and not results.get(path) and url not in failed.copy():
                failed.append(url)
        outputs = {**saved, **{url: results[path][0] for url, path in ready.items() if results.get(path)}}
        return ready, [*saved.values(), *sources], [outputs[url] for url in order if url in outputs]
    return ready, sources, [item for path in sources for item in results.get(path, ())]
