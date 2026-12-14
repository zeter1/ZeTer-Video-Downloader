"""Conservative recovery of owned yt-dlp workspaces after interruption."""

import json
import os
import re
import tempfile
from pathlib import Path

from src.core.constants import VIDEO_MAX_HEIGHT, VIDEO_TARGET_HEIGHT
from src.core.download_temp import (
    owned_resume_directory, plain_download_path, resume_media_title, resume_workspace_key,
    download_workspace_sizes, download_workspace_progress,
)

STRATEGY_MARKER = ".zvd-strategy"
_COMPONENT = re.compile(r"\.f[\w-]+\.[^.]+$", re.ASCII)
_NATIVE_HTTP = re.compile(
    r"^ZVD-[0-9a-f]{8} \[native-(https?)(?:\+(https?))?-"
    r"([A-Za-z0-9_-]+)(?:\+([A-Za-z0-9_-]+))?\] "
)
_MEDIA_EXTENSIONS = {".mp4", ".m4a", ".webm", ".mkv", ".aac", ".opus", ".ogg", ".mp3"}


def saved_title(workspace):
    """Reuse the original sanitized title without relaxing format/protocol isolation."""
    if not owned_resume_directory(workspace):
        return None
    titles = set()
    for path in workspace.iterdir():
        if not plain_download_path(path):
            continue
        if not (path.name.endswith(".part") or _COMPONENT.search(path.name)):
            continue
        name = resume_media_title(path, workspace)
        if name == path.name:
            continue
        if name.endswith(".part"):
            name = name[:-5]
        if Path(name).suffix.casefold() not in _MEDIA_EXTENSIONS:
            continue
        if _COMPONENT.search(name):
            name = _COMPONENT.sub("", name)
        else:
            name = Path(name).stem
        if name:
            titles.add(name)
    return next(iter(titles)) if len(titles) == 1 else None


def preferred_saved_format_selector(workspace, language):
    """Reuse an existing native HTTP format only when its live metadata meets 1080p."""
    if not owned_resume_directory(workspace):
        return None
    groups = {}
    for path in workspace.iterdir():
        if not plain_download_path(path) or resume_media_title(path, workspace) == path.name:
            continue
        name = path.name.removesuffix(".part")
        if not (path.name.endswith(".part") or _COMPONENT.search(name)):
            continue
        if Path(name).suffix.casefold() not in _MEDIA_EXTENSIONS:
            continue
        match = _NATIVE_HTTP.match(name)
        if not match:
            continue
        vproto, aproto, video, audio = match.groups()
        if bool(aproto) != bool(audio):
            continue
        groups[match.groups()] = groups.get(match.groups(), 0) + path.stat().st_size
    if not groups:
        return None
    vproto, aproto, video, audio = max(groups, key=groups.get)
    cap = f"[height={VIDEO_TARGET_HEIGHT}][height<={VIDEO_MAX_HEIGHT}]"
    lang = f"[language^=?{language}]" if language else ""
    # yt-dlp compares unquoted numeric filter values as numbers, but format IDs are strings.
    video_filter = f'[format_id="{video}"]{cap}[protocol={vproto}]{lang}'
    if audio:
        return f'bestvideo*{video_filter}+bestaudio[format_id="{audio}"][protocol={aproto}]{lang}'
    return f"best{video_filter}"


def resume_plan_changed(line, previous_files, *, external=False):
    """Explain incompatible saved files without claiming that all bytes are lost."""
    if not line.startswith("[DOWNLOAD_PLAN]"):
        return False
    fields = dict(re.findall(r"\b(format_id|protocol)=([^\s]+)", line))
    if not fields.get("format_id") or not fields.get("protocol"):
        return False
    prefixes = set()
    for entry in previous_files or ():
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        if not name.endswith(".part") or Path(name.removesuffix(".part")).suffix.casefold() not in _MEDIA_EXTENSIONS:
            continue
        match = re.match(r"^ZVD-[0-9a-f]{8} \[([^\]]+)\] ", name)
        if match:
            prefixes.add(match.group(1))
    mode = "external" if external else "native"
    return bool(prefixes and f"{mode}-{fields['protocol']}-{fields['format_id']}" not in prefixes)


def _read_strategy_state(workspace):
    marker = workspace / STRATEGY_MARKER
    if not plain_download_path(marker) or marker.stat().st_size > 65536:
        return {}
    try:
        state = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("before"), dict):
            return {}
        if any(not isinstance(size, int) for size in state["before"].values()):
            return {}
        return state
    except (ValueError, UnicodeError):
        return {}


def _productive_strategy(workspace, state):
    if state.get("active") and download_workspace_progress(
            state["before"], download_workspace_sizes(workspace)):
        return state["active"]
    return state.get("productive")


def prefer_saved_strategy(workspace, strategies):
    """Prefer a productive full-quality selector, not a low-quality fallback."""
    try:
        if not owned_resume_directory(workspace) or not saved_title(workspace):
            return strategies
        state = _read_strategy_state(workspace)
        name = _productive_strategy(workspace, state) or state.get("active")
        preferred = next((s for s in strategies if s["name"] == name
                          and not s.get("progressive_format") and not s.get("fallback_format")), None)
        if preferred is not None:
            return [preferred, *(s for s in strategies if s is not preferred)]
    except OSError:
        pass
    return strategies


def remember_strategy(workspace, strategy):
    """Atomic checkpoint with byte counts, so unsuccessful retries do not erase progress."""
    temp = None
    try:
        if not owned_resume_directory(workspace):
            return
        marker = workspace / STRATEGY_MARKER
        if marker.exists() and not plain_download_path(marker):
            return
        state = _read_strategy_state(workspace)
        checkpoint = {"active": strategy["name"], "productive": _productive_strategy(workspace, state),
                      "before": download_workspace_sizes(workspace)}
        with tempfile.NamedTemporaryFile(dir=workspace, prefix=".zvd-strategy-", delete=False,
                                         mode="w", encoding="utf-8") as handle:
            temp = Path(handle.name)
            json.dump(checkpoint, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, marker)
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def recover_completed_video(app, workspace, video_dir, url, expected_video_id):
    """Publish a validated target-quality final output, including preserved sibling workspaces."""
    key = resume_workspace_key(workspace)
    if not key:
        return False, None
    candidates = []
    try:
        for directory in sorted(workspace.parent.glob(f"resume-v1-{key}*")):
            if resume_workspace_key(directory) != key or not owned_resume_directory(directory):
                continue
            for path in directory.iterdir():
                title = resume_media_title(path, directory)
                if (title == path.name or not plain_download_path(path)
                        or path.suffix.casefold() != ".mp4"
                        or _COMPONENT.search(title)
                        or title.endswith(".temp.mp4")):
                    continue
                candidates.append(path)
    except OSError:
        return False, None
    for path in candidates:
        if app.cancel_flag.is_set():
            return True, None
        width, height = app.get_video_dimensions(str(path))
        if not (0 < height <= VIDEO_MAX_HEIGHT and
                (height >= VIDEO_TARGET_HEIGHT or (width >= 1920 and height > 720 and width > height))):
            continue
        # A separately downloaded video track is not a finished movie.
        if not app.has_audio_stream(str(path)):
            continue
        valid, reason = app.validate_downloaded_video(str(path), url)
        if not valid:
            app.log(f"Сохранённый MP4 не прошёл проверку: {reason}", "WARNING")
            continue
        if app.cancel_flag.is_set():
            return True, None
        app.log(f"Готовый MP4 восстановлен без повторной загрузки: {path.name}", "SUCCESS")
        result = app.finalize_downloaded_video_file(str(path), video_dir, expected_video_id, url=url)
        if result:
            app._log_video_info(result)
            app.cleanup_download_temp_files(path.parent, expected_video_id=expected_video_id,
                                           final_video_path=result, reason="download_success_temp_dir")
            app.record_problem("Восстановлен готовый MP4 прерванной загрузки", "INFO",
                               "yt_dlp_saved_mp4_recovered",
                               {"url": url, "result_path": result})
        return True, result
    return False, None
