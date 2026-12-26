"""Основной цикл yt-dlp: максимум 1080p, поиск 1080p до низкого fallback.

Автоматически выделено из прежнего модуля video_download.py без изменения тел методов.
"""

from pathlib import Path
from typing import Dict, List, Optional
import subprocess
import time
import traceback

from src.core.constants import DOWNLOAD_TIMEOUT_SEC, YT_DLP_NETWORK_RETRY_PAUSE_SEC
from src.core.download_temp import plain_download_path, download_workspace_sizes
from src.core.errors import CommandCancelledError, ProblematicDownloadSkipped
from src.downloads.youtube_attempt import build_attempt_context, log_first_attempt, prepare_download_setup
from src.downloads.youtube_command import build_ytdlp_download_command
from src.downloads.youtube_failure_reporting import report_failed_attempt
from src.downloads.youtube_finalize import (
    finalize_lower_quality_candidate, record_all_strategies_failed,
)
from src.downloads.youtube_success import discard_quality_candidate, handle_successful_attempt, find_completed_attempt_output
from src.downloads.youtube_recovery import (
    handle_postprocessing_failure, record_orchestration_exception,
)
from src.downloads.youtube_retry import (
    download_failure_code, has_auth_error, has_critical_error, has_youtube_retry_error,
)
from src.downloads.youtube_strategy_catalog import build_ytdlp_strategy_plan
from src.downloads.youtube_resume import recover_completed_video, prefer_saved_strategy, remember_strategy
from src.downloads.youtube_queue_policy import (
    MediaAccessFailures, RetryBudget, auth_scope, deferred_strategy_order, queue_capabilities, transfer_growth,
)
from src.downloads.youtube_candidate_formats import (
    exclude_downloaded_lower_formats, quality_catalog_miss, quality_catalog_scope,
    require_better_video, selection_scope,
)


class YouTubeDownloaderMixin:
    def method_yt_dlp(self, url: str) -> Optional[str | tuple[str, str]]:
        setup = prepare_download_setup(self, url)
        video_dir = setup.video_dir
        quality = setup.quality
        expected_video_id = setup.expected_video_id
        download_temp_dir = setup.download_temp_dir
        video_files_before = setup.video_files_before
        quality_candidate_dir = setup.quality_candidate_dir
        proxy_args = setup.proxy_args
        proxy_enabled = setup.proxy_enabled
        proxy_url_masked = setup.proxy_url_masked
        audio_only = quality == "audio"
        if not audio_only:
            recovered, path = recover_completed_video(self, download_temp_dir, video_dir, url, expected_video_id)
            if recovered:
                return path
        video_path = None
        best_lower_candidate_path: Optional[str] = None
        best_lower_candidate_height = -1
        best_lower_candidate_width = -1
        verified_reserve_height = None
        force_progressive_fallback = False
        skip_risky_any_formats = False
        postprocessing_failure_count = 0
        strategies, default_network_args, fast_fragments = build_ytdlp_strategy_plan(
            self, url, quality
        )
        capabilities = queue_capabilities(self)
        deferred = capabilities.deferred(url)
        if deferred:
            strategies = deferred_strategy_order(strategies)
        else:
            strategies = capabilities.order_strategies(strategies)
        queue_pressure = self.is_youtube_url(url) and capabilities.network_pressure(url)
        strategies = prefer_saved_strategy(download_temp_dir, strategies)
        success_video = False
        last_error    = None
        had_network_failure = False
        network_failure_count = 0
        slow_network_failure_count = 0
        attempt_summaries: List[Dict] = []
        auth_rejected_scopes = set()
        retry_budget = RetryBudget(deferred=deferred)
        tried_any = False
        prefer_any = False
        downloaded_lower_formats = {}
        catalog_misses = {}
        media_access_failures = MediaAccessFailures()
        for attempt, strategy in enumerate(strategies, 1):
            if success_video or self.cancel_flag.is_set():
                break
            if retry_budget.exhausted():
                self.record_problem(
                    "Остановлен повторный перебор неуспешных стратегий для одного видео",
                    "WARNING", "yt_dlp_retry_budget_exhausted",
                    {"url": url, "failed_attempts": retry_budget.failed_attempts,
                     "failed_elapsed_sec": round(retry_budget.failed_elapsed_sec, 2),
                     "network_stalled_sec": round(retry_budget.network_stalled_sec, 2),
                     "saved_candidate": bool(best_lower_candidate_path),
                     "saved_candidate_height": best_lower_candidate_height},
                )
                break
            skip_reason = capabilities.skip_reason(strategy)
            if not skip_reason and auth_scope(strategy) in auth_rejected_scopes:
                skip_reason = "authentication_scope_already_rejected_for_video"
            if skip_reason:
                self.record_problem(
                    "Пропущена стратегия с уже подтверждённым ограничением",
                    "INFO", "yt_dlp_strategy_skipped",
                    {"url": url, "strategy": strategy["name"], "reason": skip_reason},
                )
                continue
            if prefer_any and not (strategy.get("progressive_format") or strategy.get("fallback_format")):
                continue
            if force_progressive_fallback and not strategy.get('progressive_format'):
                continue
            if skip_risky_any_formats and strategy.get('fallback_format'):
                continue
            if (verified_reserve_height is not None and best_lower_candidate_path
                    and not plain_download_path(Path(best_lower_candidate_path))):
                verified_reserve_height = None
                best_lower_candidate_path = None
                best_lower_candidate_height = best_lower_candidate_width = -1
                downloaded_lower_formats.clear()
                catalog_misses.clear()
            # A reserve without measured dimensions keeps the prior fallback behaviour.
            if (best_lower_candidate_path and verified_reserve_height is None
                    and strategy.get('progressive_format')):
                break
            sizes_before = download_workspace_sizes(download_temp_dir)
            # Once a route stalls without any media, avoid multiplying the
            # next attempt's transport time by CLI retries. Existing bytes
            # and normal transfers retain their original retry settings.
            if (self.is_youtube_url(url) and not any(sizes_before.values())
                    and (network_failure_count > 0 or queue_pressure)):
                strategy = dict(strategy, retries=0)
            (
                cmd_v,
                ejs_args,
                strategy_retries,
                strategy_fragment_retries,
                strategy_socket_timeout,
            ) = build_ytdlp_download_command(
                self, url, strategy, default_network_args, download_temp_dir, proxy_args
            )
            scope = selection_scope(strategy)
            lower_format_ids = downloaded_lower_formats.get(scope) if verified_reserve_height is None else None
            catalog_key, profile = quality_catalog_scope(
                strategy, default_network_args, ejs_args, verified_reserve_height, lower_format_ids)
            known = catalog_misses.get(catalog_key, ())
            # Under the same filters, any-protocol includes both narrower profiles.
            if profile in known or "any" in known:
                self.record_problem(
                    "Пропущён повторный запрос к уже проверенному каталогу", "INFO",
                    "yt_dlp_quality_catalog_reused",
                    {"url": url, "strategy": strategy["name"], "saved_height": verified_reserve_height},
                )
                continue
            if verified_reserve_height is None:
                cmd_v = exclude_downloaded_lower_formats(cmd_v, lower_format_ids)
            else:
                cmd_v = require_better_video(cmd_v, verified_reserve_height)
            media_scope, media_variant = media_access_failures.scope(catalog_key, profile, cmd_v)
            if media_access_failures.rejected(media_scope, media_variant):
                self.record_problem(
                    "Пропущён повторный запрос медиаданных после отказа HTTP 403",
                    "INFO", "yt_dlp_media_access_scope_reused",
                    {"url": url, "strategy": strategy["name"]},
                )
                continue
            if attempt > 1:
                self.log(f"🔄 Попытка {attempt}/{len(strategies)}: {strategy['name']}", "INFO")
            attempt_started = time.monotonic()
            try:
                if attempt == 1:
                    log_first_attempt(
                        self, quality, fast_fragments, strategy, strategy_retries,
                        strategy_fragment_retries, strategy_socket_timeout,
                        proxy_enabled, proxy_url_masked,
                    )

                attempt_context = build_attempt_context(
                    self,
                    url=url, attempt=attempt, strategy=strategy, quality=quality,
                    expected_video_id=expected_video_id, download_temp_dir=download_temp_dir,
                    video_dir=video_dir, strategy_count=len(strategies),
                    default_network_args=default_network_args,
                    strategy_socket_timeout=strategy_socket_timeout,
                    strategy_retries=strategy_retries,
                    strategy_fragment_retries=strategy_fragment_retries,
                    proxy_enabled=proxy_enabled, proxy_url_masked=proxy_url_masked,
                    ejs_args=ejs_args,
                )
                tried_any |= bool(strategy.get("fallback_format"))
                prefer_any = False
                remember_strategy(download_temp_dir, strategy)
                res_v = self.run_command(
                    cmd_v, DOWNLOAD_TIMEOUT_SEC, "yt_dlp_download", attempt_context
                )
                attempt_elapsed = time.monotonic() - attempt_started

                if self.cancel_flag.is_set():
                    self.log("🛑 Загрузка остановлена пользователем", "WARNING")
                    break

                if res_v.returncode == 0:
                    if audio_only:
                        source = find_completed_attempt_output(
                            self, res_v, url, download_temp_dir, video_files_before, expected_video_id, audio=True)
                        if source:
                            capabilities.observe(strategy, url, success=True)
                            return source, next((line.removeprefix("[ZVD_DURATION] ").strip() for line in (res_v.stdout or "").splitlines()
                                                if line.startswith("[ZVD_DURATION] ")), "")
                        self.record_problem("Не удалось подтвердить путь загруженной аудиодорожки",
                                            "ERROR", "audio_download_path_missing", {"url": url})
                        return None
                    decision = handle_successful_attempt(
                        self, result=res_v, url=url, attempt=attempt, strategy=strategy,
                        command=cmd_v, download_temp_dir=download_temp_dir,
                        video_dir=video_dir, quality_candidate_dir=quality_candidate_dir,
                        video_files_before=video_files_before, expected_video_id=expected_video_id,
                        best_candidate_path=best_lower_candidate_path,
                        best_candidate_height=best_lower_candidate_height,
                        best_candidate_width=best_lower_candidate_width,
                        attempt_summaries=attempt_summaries,
                    )
                    if decision.last_error:
                        last_error = decision.last_error
                    if getattr(decision, "semantic_failure", False):
                        retry_budget.failed(attempt_elapsed)
                    if decision.candidate_path is not None:
                        if decision.candidate_path != best_lower_candidate_path:
                            verified_reserve_height = getattr(decision, "verified_candidate_height", None)
                        best_lower_candidate_path = decision.candidate_path
                        best_lower_candidate_height = decision.candidate_height
                        best_lower_candidate_width = decision.candidate_width
                        format_id = getattr(decision, "lower_video_format_id", None)
                        if format_id:
                            downloaded_lower_formats.setdefault(scope, set()).add(format_id)
                    if decision.action == "fatal":
                        return None
                    if decision.action == "success":
                        capabilities.observe(strategy, url, success=True)
                        video_path = decision.video_path
                        success_video = True
                        break
                    continue
                else:
                    _, confirmed_catalog_miss = quality_catalog_miss(res_v)
                    if confirmed_catalog_miss:
                        catalog_misses.setdefault(catalog_key, set()).add(profile)
                        if verified_reserve_height is not None:
                            self.record_problem(
                                "В каталоге нет формата лучше сохранённого резерва", "INFO",
                                "yt_dlp_quality_catalog_no_upgrade",
                                {"url": url, "strategy": strategy["name"],
                                 "saved_height": verified_reserve_height},
                            )
                            continue
                    gained, progressed = transfer_growth(
                        sizes_before, download_workspace_sizes(download_temp_dir), attempt_elapsed)
                    failure = report_failed_attempt(
                        self, url=url, attempt=attempt, strategy=strategy, command=cmd_v,
                        result=res_v, elapsed_sec=attempt_elapsed,
                        socket_timeout=strategy_socket_timeout, proxy_enabled=proxy_enabled,
                        proxy_url_masked=proxy_url_masked,
                        network_failure_count=network_failure_count,
                        slow_network_failure_count=slow_network_failure_count,
                        attempt_summaries=attempt_summaries, strategy_count=len(strategies),
                        download_temp_dir=download_temp_dir, expected_video_id=expected_video_id,
                        progressed=progressed, gained_bytes=gained,
                    )
                    last_error = failure.last_error
                    stderr_lower = failure.error_lower
                    network_failure_count = failure.network_failure_count
                    slow_network_failure_count = failure.slow_network_failure_count
                    is_network_error = failure.is_network_error
                    failure_analysis = failure.failure_analysis
                    if (self.is_youtube_url(url) and not progressed
                            and failure_analysis.get("kind") == "media_access_forbidden"):
                        media_access_failures.observe(media_scope, media_variant)
                    retry_budget.failed(attempt_elapsed, network=is_network_error, progressed=progressed)
                    if is_network_error:
                        had_network_failure = True
                        if not progressed:
                            capabilities.network_stalled(url)
                        else:
                            capabilities.transfer_progressed(url)
                    capabilities.observe(
                        strategy, url, last_error,
                        confirmed_catalog_miss=confirmed_catalog_miss and not lower_format_ids,
                        stalled_network=is_network_error and not progressed,
                    )
                    if confirmed_catalog_miss:
                        continue

                    if failure_analysis.get("stage") == "postprocessing_merge":
                        (
                            postprocessing_failure_count,
                            skip_risky_any_formats,
                            force_progressive_fallback,
                        ) = handle_postprocessing_failure(
                            self, url=url, attempt=attempt, strategy=strategy, command=cmd_v,
                            result=res_v, failure_analysis=failure_analysis,
                            attempt_summaries=attempt_summaries,
                            download_temp_dir=download_temp_dir,
                            expected_video_id=expected_video_id,
                            failure_count=postprocessing_failure_count,
                            skip_risky_any_formats=skip_risky_any_formats,
                            force_progressive_fallback=force_progressive_fallback,
                        )
                        continue

                    if has_auth_error(stderr_lower):
                        auth_rejected_scopes.add(auth_scope(strategy))
                        if attempt < len(strategies):
                            self.log(
                                "🔐 YouTube запросил авторизацию или проверку «не робот»; "
                                "пробую другую стратегию...",
                                "WARNING"
                            )
                            if self.cancel_flag.is_set():
                                break
                            continue
                        self.log(
                            "❌ Не удалось скачать: YouTube потребовал авторизацию",
                            "ERROR"
                        )
                        break

                    if not is_network_error and "po token" in stderr_lower:
                        if attempt < len(strategies):
                            self.log(
                                "⚠️ YouTube GVS PO Token warning: это проблема конкретного клиента/формата, "
                                "а не доказательство недоступности видео. Пробую следующую стратегию...",
                                "WARNING"
                            )
                            if self.cancel_flag.is_set():
                                break
                            continue

                    if has_critical_error(stderr_lower):
                        self.log(f"❌ Видео недоступно: {last_error[:200]}", "ERROR")
                        break

                    if is_network_error:
                        if network_failure_count == 3 and not proxy_enabled:
                            self.log(
                                "🌐 Уже 3 одинаковых сетевых сбоя googlevideo.com без proxy. "
                                "Это похоже не на качество/формат, а на сетевой путь до CDN. "
                                "Попробуйте включить VPN/proxy и прописать proxy в настройках.",
                                "WARNING"
                            )
                            self.record_problem(
                                "Повторные Read timed out/SSL/10054 от googlevideo.com без proxy",
                                "WARNING", "yt_dlp_repeated_googlevideo_network_errors_no_proxy",
                                {
                                    "url": url,
                                    "attempt": attempt,
                                    "network_failure_count": network_failure_count,
                                    "attempt_summaries": attempt_summaries[-5:],
                                    "recommendation": (
                                        "Добавить/включить proxy/VPN. Для локального proxy обычно подходят "
                                        "socks5://127.0.0.1:1080 или http://127.0.0.1:7890."
                                    ),
                                },
                                command=cmd_v, stdout=res_v.stdout, stderr=res_v.stderr
                            )

                        too_many_network_failures = (
                            self._should_fast_fail_youtube_network(
                                network_failure_count,
                                slow_network_failure_count,
                            )
                        )
                        # Several other URLs already failed on this route. Check one
                        # different full-HD protocol and one progressive route before
                        # deferring; productive partial downloads use the old budget.
                        if (queue_pressure and not progressed and not best_lower_candidate_path
                                and not deferred):
                            too_many_network_failures = True
                        if too_many_network_failures:
                            if not tried_any and not skip_risky_any_formats and not strategy.get("progressive_format"):
                                prefer_any = True
                                self.log("🌐 Проверяю другие протоколы с тем же приоритетом 1080p", "INFO")
                                continue
                            if not strategy.get('progressive_format'):
                                force_progressive_fallback = True
                                self.log(
                                    "⚠️ High-quality DASH повторно рвётся по сети. "
                                    "Не бросаю видео: перехожу сразу к цельному MP4 fallback.",
                                    "WARNING"
                                )
                                self.record_problem(
                                    "После повторных сетевых разрывов high-quality переключён на progressive fallback",
                                    "WARNING", "yt_dlp_network_fast_fail_to_progressive",
                                    {
                                        "url": url,
                                        "attempt": attempt,
                                        "strategy": strategy["name"],
                                        "attempt_elapsed_sec": round(attempt_elapsed, 2),
                                        "network_failure_count": network_failure_count,
                                        "slow_network_failure_count": slow_network_failure_count,
                                        "best_lower_candidate_height": best_lower_candidate_height,
                                        "last_error": last_error,
                                    },
                                    command=cmd_v, stdout=res_v.stdout, stderr=res_v.stderr
                                )
                                continue
                            self.log(
                                "⚠️ Сеть повторно рвала соединение даже на progressive fallback; "
                                "останавливаю попытки для этого видео",
                                "WARNING"
                            )
                            break

                        if attempt < len(strategies):
                            self.log(
                                "⚠️ Сетевая ошибка/тайм-аут googlevideo.com. "
                                f"Пауза {YT_DLP_NETWORK_RETRY_PAUSE_SEC} сек, затем следующая стратегия "
                                f"({network_failure_count} сетевых сбоев по этому видео)...",
                                "WARNING"
                            )
                            if self.cancel_flag.wait(YT_DLP_NETWORK_RETRY_PAUSE_SEC):
                                break
                            continue
                        break

                    if has_youtube_retry_error(stderr_lower):
                        if attempt < len(strategies):
                            self.log("⚠️ YouTube блокировка, пробую другой метод...", "WARNING")
                            if self.cancel_flag.is_set():
                                break
                            continue
                        else:
                            self.log(
                                f"❌ Все {len(strategies)} стратегий заблокированы YouTube", "ERROR"
                            )
                            self.log("💡 Попробуйте обновить yt-dlp: pip install -U yt-dlp", "INFO")
                            break
                    else:
                        self.log(f"❌ Ошибка (код {res_v.returncode}): {last_error[:250]}", "ERROR")
                        if attempt < len(strategies):
                            if self.cancel_flag.wait(3):
                                break
                            continue
                        break

            except ProblematicDownloadSkipped:
                # Это не ошибка всей программы: ролик слишком медленный на текущем VPN/CDN.
                # Прекращаем перебор стратегий для него и отдаём в download_single_video,
                # чтобы ссылка попала в отдельный txt внутри «Обработать вручную».
                raise
            except CommandCancelledError:
                self.log("🛑 Загрузка остановлена пользователем", "WARNING")
                break
            except subprocess.TimeoutExpired as error:
                # run_command уже остановил процесс и записал подробности в Логи проблем.
                had_network_failure = True
                elapsed = time.monotonic() - attempt_started
                _, progressed = transfer_growth(sizes_before, download_workspace_sizes(download_temp_dir), elapsed)
                retry_budget.failed(elapsed, network=True, progressed=progressed)
                if not progressed:
                    capabilities.network_stalled(url)
                    capabilities.observe(strategy, url, stalled_network=True)
                    network_failure_count += 1
                    if network_failure_count >= 2 or (queue_pressure and not deferred):
                        if tried_any or skip_risky_any_formats:
                            force_progressive_fallback = True
                        else:
                            prefer_any = True
                else:
                    capabilities.transfer_progressed(url)
                reason = getattr(error, "reason", "command_timeout")
                last_error = f"{reason}: {error.timeout} sec"
                attempt_summaries.append({
                    "attempt": attempt, "strategy": strategy["name"],
                    "failure_kind": reason, "failure_stage": "download_watchdog",
                    "effective_timeout_sec": error.timeout,
                })
                reason_text = {
                    "output_inactivity": "нет нового вывода",
                    "progress_stall": "нет прогресса",
                    "zero_speed_stall": "нулевая скорость",
                    "command_timeout": "превышено время ожидания",
                }.get(reason, "превышено время ожидания")
                self.log(f"⏰ Остановлена попытка: {reason_text}; порог {error.timeout} сек", "ERROR")
                if attempt < len(strategies):
                    continue
                break
            except KeyboardInterrupt:
                self.log("🛑 Загрузка прервана пользователем", "WARNING")
                raise
            except Exception as e:
                retry_budget.failed(time.monotonic() - attempt_started)
                self.log(f"❌ Неожиданная ошибка: {str(e)}", "ERROR")
                self.file_logger.error(f"method_yt_dlp: {traceback.format_exc()}")
                record_orchestration_exception(
                    self, error=e, url=url, attempt=attempt, strategy=strategy,
                    quality=quality, expected_video_id=expected_video_id,
                    download_temp_dir=download_temp_dir, command=cmd_v,
                    postprocessing_failure_count=postprocessing_failure_count,
                    force_progressive_fallback=force_progressive_fallback,
                    skip_risky_any_formats=skip_risky_any_formats,
                )
                if attempt < len(strategies):
                    if self.cancel_flag.wait(2):
                        break
                    continue
                break

        if not success_video and not self.cancel_flag.is_set() and best_lower_candidate_path:
            fallback_path = finalize_lower_quality_candidate(
                self, url=url, candidate_path=best_lower_candidate_path,
                candidate_width=best_lower_candidate_width,
                candidate_height=best_lower_candidate_height, video_dir=video_dir,
                expected_video_id=expected_video_id,
            )
            if fallback_path:
                video_path = fallback_path
                success_video = True
                self.cleanup_download_temp_files(
                    download_temp_dir, expected_video_id=expected_video_id,
                    final_video_path=video_path, reason="download_success_temp_dir",
                )
                discard_quality_candidate(self, quality_candidate_dir, best_lower_candidate_path)

        if not success_video and not self.cancel_flag.is_set():
            if had_network_failure and not has_auth_error(last_error or '') and not has_critical_error(last_error or ''):
                capabilities.note_transient_failure(url)
            dashboard = getattr(self, "_dashboard_session", None)
            if dashboard is not None:
                dashboard.set_download_error(url, download_failure_code(attempt_summaries))
            record_all_strategies_failed(
                self, url=url, quality=quality, expected_video_id=expected_video_id,
                last_error=last_error, strategy_count=len(strategies),
                proxy_enabled=proxy_enabled, proxy_url_masked=proxy_url_masked,
                attempt_summaries=attempt_summaries, fast_fragments=fast_fragments,
            )

        return video_path if success_video else None
