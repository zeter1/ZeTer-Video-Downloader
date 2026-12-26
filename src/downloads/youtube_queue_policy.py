"""Bounded retry policy; capability evidence lives only in the current queue."""

import re
import threading

from src.core.concurrency import ThreadSafeList
from src.core.errors import CommandCancelledError

from src.core.constants import (
    YT_DLP_MAX_FAILED_ATTEMPTS, YT_DLP_FAILED_ATTEMPT_BUDGET_SEC, YT_DLP_SOCKET_TIMEOUT,
)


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
        self.deferred_started = set()
        self.stalls = self.clean_finishes = 0
        self.constrained = False
        self.stalled_urls = set()
        self.recovery_urls = set()
        self.strategy_stalls = {}
        self.strategy_successes = {}

    def network_stalled(self, url=None):
        with self.lock:
            self.clean_finishes = 0
            self.recovery_urls.clear()
            if url is not None:
                self.stalled_urls.add(url)
                self.stalls = len(self.stalled_urls)
            else:
                self.stalls += 1
            if self.stalls >= 2:
                self.constrained = True

    def transfer_completed(self, url=None):
        with self.lock:
            self.stalls = 0
            self.stalled_urls.clear()
            if url is None or url not in self.recovery_urls:
                self.clean_finishes += 1
                if url is not None:
                    self.recovery_urls.add(url)
            if self.clean_finishes >= 2:
                self.constrained = False

    def transfer_progressed(self, url):
        """Useful persistent media growth is recovery evidence, not completion."""
        self.transfer_completed(url)

    def network_pressure(self, url):
        with self.lock:
            return len(self.stalled_urls - {url}) >= 3

    def order_strategies(self, strategies):
        # Only demote a profile after independent failures; never ban it.
        # Maintain the 1080p-first / progressive fallback partition.
        with self.lock:
            def rank(item):
                name = item["name"]
                successes = len(self.strategy_successes.get(name, ()))
                failures = len(self.strategy_stalls.get(name, ()))
                score = -1 if successes >= 2 and successes >= failures else (
                    1 if failures >= 3 and not successes else 0)
                return score
            if not any(rank(item) for item in strategies):
                return strategies
            first = bool(strategies and strategies[0].get("progressive_format"))
            return sorted(strategies, key=lambda item: (
                bool(item.get("progressive_format")) != first,
                item.get("socket_timeout", YT_DLP_SOCKET_TIMEOUT) > YT_DLP_SOCKET_TIMEOUT,
                rank(item)))

    def slots(self, maximum):
        with self.lock:
            return 1 if self.constrained else max(1, min(2, maximum))

    def deferred(self, url):
        with self.lock:
            return url in self.transient_failures

    def note_transient_failure(self, url):
        with self.lock:
            self.transient_failures.add(url)

    def deferred_urls(self, failed_urls):
        with self.lock:
            return list(dict.fromkeys(url for url in failed_urls
                                      if url in self.transient_failures and url not in self.deferred_started))

    def claim_deferred(self, url):
        with self.lock:
            if url not in self.transient_failures or url in self.deferred_started:
                return False
            self.deferred_started.add(url)
            return True

    def skip_reason(self, strategy):
        with self.lock:
            return next((self.excluded[key] for key in _capabilities(strategy)
                         if key in self.excluded), None)

    def observe(self, strategy, url, error="", success=False, confirmed_catalog_miss=False,
                stalled_network=False):
        lower = str(error or "").casefold()
        with self.lock:
            name = strategy["name"]
            if success:
                self.strategy_successes.setdefault(name, set()).add(url)
                self.strategy_stalls.get(name, set()).discard(url)
            elif stalled_network:
                self.strategy_stalls.setdefault(name, set()).add(url)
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


def deferred_strategy_order(strategies):
    """Retry a different transport first. A compatible productive .part still wins."""
    priority = ("Default Client without HTTP chunks", "Default Client small chunks no force IPv4",
                "Any Format Default small chunks", "Android Client small chunks")
    return sorted(strategies, key=lambda item: priority.index(item["name"])
                  if item["name"] in priority else len(priority))


class MediaAccessFailures:
    """Per-video evidence only; keep independent routes and selectors eligible."""

    def __init__(self):
        self.denied = {}

    @staticmethod
    def scope(catalog_key, profile, command):
        def options(names):
            return tuple((arg, command[i + 1]) for i, arg in enumerate(command[:-1])
                         if arg in names)
        transport = options({"--downloader", "--downloader-args"})
        variant = options({"--http-chunk-size", "--concurrent-fragments"})
        return (catalog_key, profile, command[command.index("-f") + 1], transport), variant

    def rejected(self, scope, variant):
        variants = self.denied.get(scope, ())
        # One distinct transfer variant may help if the denial was range-related.
        return variant in variants or len(variants) >= 2

    def observe(self, scope, variant):
        self.denied.setdefault(scope, set()).add(variant)


def transfer_growth(before, after, elapsed):
    """Credit persistent growth only. Renaming a .part is not a new transfer."""
    def totals(files):
        sizes = {}
        for name, size in files.items():
            name = name.removesuffix(".part")
            sizes[name] = max(sizes.get(name, 0), size)
        return sizes

    old = totals(before)
    gained = sum(max(0, size - old.get(name, 0)) for name, size in totals(after).items())
    # Tiny increments on failures used to reset all counters indefinitely.
    # This never stops a running download or discards resumable bytes.
    threshold = max(64 * 1024, min(256 * 1024, int(elapsed * 4096)))
    return gained, gained >= threshold


class RetryBudget:
    """Only failed work counts: a large, progressing successful file is safe."""
    def __init__(self, *, deferred=False):
        self.deferred = deferred
        self.stalled_attempts = 0
        self.failed_attempts = 0
        self.failed_elapsed_sec = 0.0
        self.network_stalled_sec = 0.0

    def failed(self, elapsed, *, network=False, progressed=False):
        self.failed_attempts += 1
        elapsed = max(0.0, elapsed)
        if network:
            self.stalled_attempts = 0 if progressed else self.stalled_attempts + 1
            self.network_stalled_sec = 0.0 if progressed else self.network_stalled_sec + elapsed
        else:
            self.failed_elapsed_sec += elapsed

    def exhausted(self):
        return (self.stalled_attempts >= (4 if self.deferred else 6) or
                self.failed_attempts >= (7 if self.deferred else YT_DLP_MAX_FAILED_ATTEMPTS) or
                self.failed_elapsed_sec >= YT_DLP_FAILED_ATTEMPT_BUDGET_SEC or
                self.network_stalled_sec >= 2 * YT_DLP_FAILED_ATTEMPT_BUDGET_SEC)


def retry_deferred_downloads(app, urls, downloaded_videos, failed_urls, problematic_downloads, *, on_ready=None):
    """Retry only transient failures, once, after all primary workers stop."""
    policy = queue_capabilities(app)
    deferred = policy.deferred_urls(failed_urls.copy())
    for url in deferred:
        if app.cancel_flag.is_set():
            break
        if not policy.claim_deferred(url):
            continue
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
            dashboard = getattr(app, "_dashboard_session", None)
            if dashboard is not None:
                dashboard.update(url, "failed")
            continue
        paths, problems = retry_downloaded.copy(), retry_problematic.copy()
        for path in paths:
            downloaded_videos.append(path)
            if on_ready is not None:
                on_ready(url, path)
        for item in problems:
            problematic_downloads.append(item)
        if paths or problems:
            while url in failed_urls.copy():
                failed_urls.remove(url)
