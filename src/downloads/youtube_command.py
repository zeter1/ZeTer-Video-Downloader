"""Сборка одной команды yt-dlp.

Owner-файл для CLI-аргументов yt-dlp, format selector, subtitles и output template.
Не определяет порядок стратегий и не интерпретирует результат процесса.
"""

from typing import Dict
from typing import List
from pathlib import Path

from src.core.constants import VIDEO_MAX_HEIGHT, YT_DLP_EXTRACTOR_RETRIES, YT_DLP_FRAGMENT_RETRIES, YT_DLP_NETWORK_RETRY_PAUSE_SEC, YT_DLP_RETRIES, YT_DLP_SOCKET_TIMEOUT
from src.core.download_temp import RESUME_RESULT_PREFIX, resume_workspace_key
from src.core.media_titles import title_metadata_for_command
from src.core.ytdlp_update import resolve_ytdlp
from src.core.session_settings import output_mode, session_setting
from src.downloads.youtube_resume import saved_title, preferred_saved_format_selector


YOUTUBE_PREFERRED_AUDIO_LANGUAGE = "ru"


def _with_youtube_language_preference(args: List[str], language: str = YOUTUBE_PREFERRED_AUDIO_LANGUAGE) -> List[str]:
    """Merge a YouTube language preference into strategy extractor args.

    YouTube may expose multiple audio tracks (original + auto-dubs).  Current
    yt-dlp versions can otherwise receive/select a translated track depending
    on the player client.  Keep every strategy-specific extractor option, but
    add one explicit language preference instead of replacing the client.
    """
    result = list(args)
    for index, value in enumerate(result[:-1]):
        if value != "--extractor-args":
            continue
        extractor_args = str(result[index + 1])
        if not extractor_args.startswith("youtube:"):
            continue
        payload = extractor_args.split(":", 1)[1]
        parts = [part for part in payload.split(";") if part]
        parts = [part for part in parts if not part.startswith("lang=")]
        parts.append(f"lang={language}")
        result[index + 1] = "youtube:" + ";".join(parts)
        return result
    result.extend(["--extractor-args", f"youtube:lang={language}"])
    return result


def video_format_args(
    progressive: bool = False,
    fallback_any: bool = False,
    format_profile: str = "",
    preferred_audio_language: str = "",
) -> List[str]:
    """Build a 1080p-capped selector with a merge-safe direct HTTP default.

    Recent YouTube HLS formats can download successfully and then fail in FFmpeg
    while merging into MKV because packet timestamps are missing. The normal
    high-quality profile therefore prefers direct HTTP/DASH formats. Riskier
    any-protocol formats remain available only in explicit fallback strategies.
    """
    profile = str(format_profile or "").strip().lower()
    language = str(preferred_audio_language or "").strip()
    language_filter = f"[language^={language}]" if language else ""
    video_language_filter = f"[language^=?{language}]" if language else ""
    if progressive:
        # For YouTube prefer a ready single-file HTTP(S) stream carrying the
        # requested language. Other sites keep the historical selector.
        preferred_http = (
            f"best[height<={VIDEO_MAX_HEIGHT}]{language_filter}"
            f"[protocol^=http][protocol!*=dash]/"
            if language_filter else ""
        )
        preferred_any = (
            f"best[height<={VIDEO_MAX_HEIGHT}]{language_filter}/"
            if language_filter else ""
        )
        selector = (
            preferred_http
            + f"best[height<={VIDEO_MAX_HEIGHT}][protocol^=http][protocol!*=dash]/"
            + preferred_any
            + f"best[height<={VIDEO_MAX_HEIGHT}]"
        )
    elif fallback_any or profile == "any":
        preferred_separate = (
            f"bestvideo*[height<={VIDEO_MAX_HEIGHT}]{video_language_filter}+bestaudio{language_filter}/"
            if language_filter else ""
        )
        preferred_combined = (
            f"best[height<={VIDEO_MAX_HEIGHT}]{language_filter}/"
            if language_filter else ""
        )
        selector = (
            preferred_separate
            + f"bestvideo*[height<={VIDEO_MAX_HEIGHT}]+bestaudio/"
            + preferred_combined
            + f"best[height<={VIDEO_MAX_HEIGHT}]"
        )
    else:
        # 1080p-first without HLS/MPEG-TS. On YouTube prefer the requested
        # language when exposed, then preserve the old direct HTTP fallbacks.
        video = f"bestvideo*[height<={VIDEO_MAX_HEIGHT}][protocol^=http][protocol!*=dash]"
        audio_any = "bestaudio[protocol^=http][protocol!*=dash]"
        combined_any = f"best[height<={VIDEO_MAX_HEIGHT}][protocol^=http][protocol!*=dash]"
        preferred_separate = ""
        preferred_combined = ""
        if language_filter:
            audio_preferred = f"bestaudio{language_filter}[protocol^=http][protocol!*=dash]"
            # Combined streams participate in quality selection too. Exclude
            # known foreign-language audio here: yt-dlp keeps a combined
            # stream's audio and would otherwise discard audio_preferred.
            video_preferred = f"{video}{video_language_filter}"
            combined_preferred = (
                f"best[height<={VIDEO_MAX_HEIGHT}]{language_filter}"
                f"[protocol^=http][protocol!*=dash]"
            )
            preferred_separate = f"{video_preferred}+{audio_preferred}/"
            preferred_combined = f"/{combined_preferred}"
        selector = f"{preferred_separate}{video}+{audio_any}{preferred_combined}/{combined_any}"
    # With YouTube language preference, restore extractor `lang` before the
    # container/bitrate tie-breakers. Other sites retain the historical sort.
    sort_order = (
        "height,lang,vext,aext,vbr,abr,res,fps"
        if language_filter
        else "height,vext,aext,vbr,abr,res,fps"
    )
    return ["-f", selector, "--format-sort-force", "-S", sort_order]


def build_ytdlp_download_command(
    app,
    url: str,
    strategy: Dict,
    default_network_args: List[str],
    download_temp_dir: Path,
    proxy_args: List[str],
):
    """Вернуть command + вычисленные retry/EJS параметры одной попытки."""
    strategy_retries = int(strategy.get('retries', YT_DLP_RETRIES))
    strategy_fragment_retries = int(
        strategy.get('fragment_retries', YT_DLP_FRAGMENT_RETRIES)
    )
    strategy_socket_timeout = int(
        strategy.get('socket_timeout', YT_DLP_SOCKET_TIMEOUT)
    )
    cmd = [
        resolve_ytdlp(getattr(app, "app_dir", None)),
        "--user-agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "--no-playlist",
        "--encoding", "utf-8",
        "--merge-output-format", "mp4",
        "--no-hls-use-mpegts",
        "--retries", str(strategy_retries),
        "--fragment-retries", str(strategy_fragment_retries),
        "--extractor-retries", str(YT_DLP_EXTRACTOR_RETRIES),
        "--retry-sleep", str(YT_DLP_NETWORK_RETRY_PAUSE_SEC),
        "--socket-timeout", str(strategy_socket_timeout),
        "--file-access-retries", "3",
        "--progress",
        "--newline",
        "--throttled-rate", "100K",
        "--continue", "--part", "--abort-on-unavailable-fragments",
        "--no-mtime",
        "--print", "before_dl:[DOWNLOAD_PLAN] id=%(id)s format_id=%(format_id)s protocol=%(protocol)s ext=%(ext)s height=%(height)s width=%(width)s vcodec=%(vcodec)s acodec=%(acodec)s language=%(language)s format_note=%(format_note)s",
        "--print", f"after_move:{RESUME_RESULT_PREFIX}%(filepath)s",
    ]
    if proxy_args:
        cmd.extend(proxy_args)
    cmd.extend(strategy.get('network_args', default_network_args))

    is_youtube = app.is_youtube_url(url)
    ejs_mode = strategy.get('ejs_mode', 'github')
    ejs_args = app.build_youtube_ejs_args(url, ejs_mode) if is_youtube else []
    cmd.extend(ejs_args)
    strategy_args = list(strategy['args'])
    if is_youtube:
        strategy_args = _with_youtube_language_preference(strategy_args)
    cmd.extend(strategy_args)
    # Override global yt-dlp configuration that would implicitly load a browser profile.
    cmd.append("--no-cookies-from-browser")
    if strategy.get("diagnostic_verbose"):
        cmd.append("--verbose")
    cmd.extend(video_format_args(
        bool(strategy.get('progressive_format')),
        bool(strategy.get('fallback_format')),
        str(strategy.get('format_profile') or ""),
        YOUTUBE_PREFERRED_AUDIO_LANGUAGE if is_youtube else "",
    ))

    audio_only = output_mode(app) == "audio"
    if audio_only:
        # A combined stream is the last resort for sites without audio-only formats.
        lang = f"[language^={YOUTUBE_PREFERRED_AUDIO_LANGUAGE}]" if is_youtube else ""
        combined = f"best[height<={VIDEO_MAX_HEIGHT}]"
        if strategy.get("progressive_format"):
            selectors = [combined]
        elif strategy.get("fallback_format"):
            selectors = ["bestaudio", combined]
        else:
            selectors = ["bestaudio[protocol^=http][protocol!*=dash]"]
        cmd[cmd.index("-f") + 1] = "/".join(
            choice for item in selectors for choice in ([item + lang, item] if lang else [item]))
        cmd[cmd.index("-S") + 1] = "lang,abr,asr,height"
        cmd.extend(["--print", "after_move:[ZVD_DURATION] %(duration)s"])
    elif (is_youtube and not strategy.get("progressive_format") and not strategy.get("fallback_format")
            and strategy.get("format_profile") != "any" and "--downloader" not in strategy_args):
        saved_selector = preferred_saved_format_selector(download_temp_dir, YOUTUBE_PREFERRED_AUDIO_LANGUAGE)
        if saved_selector:
            index = cmd.index("-f") + 1
            cmd[index] = saved_selector + "/" + cmd[index]

    if not audio_only and session_setting(app, "download_subtitles"):
        cmd.extend(["--write-sub", "--write-auto-sub", "--sub-lang", "ru,en"])

    # --trim-filenames also truncates the directory on current yt-dlp.
    # Limit only the title so the format prefix survives in deep paths.
    name_template = "%(title).150B.%(ext)s"
    key = resume_workspace_key(download_temp_dir)
    if key:
        transport = "external" if "--downloader" in strategy_args else "native"
        original_title = saved_title(download_temp_dir)
        if original_title:
            name_template = original_title.replace("%", "%%") + ".%(ext)s"
        name_template = f"ZVD-{key[:8]} [{transport}-%(protocol)s-%(format_id)s] {name_template}"
    # Preserve the untruncated extractor title independently of the stable
    # transfer filename. Existing partial downloads retain their exact names.
    title_file = title_metadata_for_command(download_temp_dir)
    if title_file is not None:
        cmd.extend(["--print-to-file", "before_dl:%(title)j",
                    str(title_file).replace("%", "%%")])
    # The existing directory is literal even when its name contains a percent sign.
    output_template = Path(str(download_temp_dir).replace("%", "%%")) / name_template
    cmd.extend([
        "--windows-filenames",
        "-o", str(output_template), url,
    ])
    return (
        cmd,
        ejs_args,
        strategy_retries,
        strategy_fragment_retries,
        strategy_socket_timeout,
    )
