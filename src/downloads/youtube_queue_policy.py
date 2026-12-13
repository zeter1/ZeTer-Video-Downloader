"""Bounded retry policy; capability evidence lives only in the current queue."""

import re
import threading

from src.core.concurrency import ThreadSafeList
from src.core.errors import CommandCancelledError

from src.core.constants import YT_DLP_MAX_FAILED_ATTEMPTS, YT_DLP_FAILED_ATTEMPT_BUDGET_SEC


_STATE_LOCK = threading.Lock()


def auth_scope(strategy):
    """Network/chunk variations do not change authentication capability."""
    args = list(strategy.get("args", []))
    clients = re.findall(r"player_client=([^;\s]+)", " ".join(args))
    return tuple(clients) or ("default",)


def _capabilities(strategy):
    keys = []
    if "--force-ipv6" in strategy.get("network_args", []):
        keys.append("ipv6_dns")
    if "ios" in auth_scope(strategy):
        profile = "progressive" if strategy.get("progressive_format") else (
            "any" if strategy.get("fallback_format") else strategy.get("format_profile") or "direct_http")
        keys.append("ios_formats:" + profile)
    return keys


class QueueCapabilities:
    def __init__(self):
        self.lock = threading.Lock()
        self.excluded = {}
        self.ios_failed_videos = {}
        self.transient_failures = set()

    def note_transient_failure(self, url):
        with self.lock:
            self.transient_failures.add(url)

    def deferred_urls(self, failed_urls):
        with self.lock:
            return list(dict.fromkeys(url for url in failed_urls if url in self.transient_failures))

    def skip_reason(self, strategy):
        with self.lock:
            return next((self.excluded[key] for key in _capabilities(strategy)
                         if key in self.excluded), None)

    def observe(self, strategy, url, error="", success=False, confirmed_catalog_miss=False):
        lower = str(error or "").casefold()
        with self.lock:
            for key in _capabilities(strategy):
                if key == "ipv6_dns" and any(marker in lower for marker in (
                        "getaddrinfo failed", "name or service not known", "nodename nor servname")):
                    self.excluded[key] = "ipv6_dns_resolution_failed"
                elif key.startswith("ios_formats:"):
                    if success:
                        self.ios_failed_videos.pop(key, None)
                        self.excluded.pop(key, None)
                    elif confirmed_catalog_miss:
                        videos = self.ios_failed_videos.setdefault(key, set())
                        videos.add(url)
                        # A single video's catalog is not evidence about other videos.
                        if len(videos) >= 3:
                            self.excluded[key] = "ios_format_unavailable_on_three_videos"


def reset_queue_capabilities(app):
    with _STATE_LOCK:
        app.youtube_queue_capabilities = QueueCapabilities()


def queue_capabilities(app):
    with _STATE_LOCK:
        state = getattr(app, "youtube_queue_capabilities", None)
        if state is None:
            state = app.youtube_queue_capabilities = QueueCapabilities()
        return state


class RetryBudget:
    """Only failed work counts: a large, progressing successful file is safe."""
    def __init__(self):
        self.failed_attempts = 0
        self.failed_elapsed_sec = 0.0
        self.network_stalled_sec = 0.0

    def failed(self, elapsed, *, network=False, progressed=False):
        self.failed_attempts += 1
        elapsed = max(0.0, elapsed)
        if network:
            self.network_stalled_sec = 0.0 if progressed else self.network_stalled_sec + elapsed
        else:
            self.failed_elapsed_sec += elapsed

    def exhausted(self):
        return (self.failed_attempts >= YT_DLP_MAX_FAILED_ATTEMPTS or
                self.failed_elapsed_sec >= YT_DLP_FAILED_ATTEMPT_BUDGET_SEC or
                self.network_stalled_sec >= 2 * YT_DLP_FAILED_ATTEMPT_BUDGET_SEC)


def retry_deferred_downloads(app, urls, downloaded_videos, failed_urls, problematic_downloads):
    """Retry only transient failures, once, after all primary workers stop."""
    deferred = queue_capabilities(app).deferred_urls(failed_urls.copy())
    for url in deferred:
        if app.cancel_flag.is_set():
            break
        app.log(f"Повтор после основной очереди: {url}", "INFO")
        retry_failed, retry_problematic = ThreadSafeList(), ThreadSafeList()
        retry_downloaded = ThreadSafeList()
        try:
            app.download_single_video_task(url, urls.index(url), retry_downloaded,
                                           retry_failed, retry_problematic, count_progress=False)
        except CommandCancelledError:
            app.cancel_flag.set()
            break
        except Exception as error:
            app.record_problem("Deferred download worker failed", "ERROR",
                               "download_worker_failed", {"url": url}, error)
            continue
        paths, problems = retry_downloaded.copy(), retry_problematic.copy()
        for path in paths:
            downloaded_videos.append(path)
        for item in problems:
            problematic_downloads.append(item)
        if paths or problems:
            while url in failed_urls.copy():
                failed_urls.remove(url)
