"""Keep extractor titles separate from resumable transfer filenames."""

import hashlib
import json
import os
from pathlib import Path
import re

from src.core.download_temp import (
    TITLE_METADATA, owned_resume_directory, plain_download_path, resume_media_title,
)

_MAX_METADATA_BYTES = 1024 * 1024
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9\u00b9\u00b2\u00b3]|LPT[1-9\u00b9\u00b2\u00b3])', re.I)


def title_metadata_for_command(directory: Path):
    """Only let yt-dlp append to a regular file in its own workspace."""
    try:
        if not owned_resume_directory(directory):
            return None
        path = directory / TITLE_METADATA
        try:
            path.lstat()
        except FileNotFoundError:
            return path
        return path if plain_download_path(path) else None
    except OSError:
        return None


def _read_title(path: Path):
    try:
        if not plain_download_path(path) or path.stat().st_size > _MAX_METADATA_BYTES:
            return None
        with path.open("r", encoding="utf-8-sig") as source:
            latest = None
            for line in source:
                try:
                    value = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(value, str) and value.strip() and value != "NA":
                    latest = value
            return latest
    except (OSError, UnicodeError):
        return None


def candidate_title_path(media: Path) -> Path:
    digest = hashlib.sha256(media.name.encode("utf-8", "surrogatepass")).hexdigest()
    return media.parent / (".zvd-title-" + digest[:24] + ".jsonl")


def _candidate_directory(directory: Path) -> bool:
    return (
        directory.name.startswith("candidate-")
        and directory.parent.name == "_quality_candidates"
        and plain_download_path(directory.parent, directory=True)
        and plain_download_path(directory, directory=True)
    )


def original_download_title(media: Path):
    """Read only metadata attached to an owned transfer or quality candidate."""
    try:
        if (owned_resume_directory(media.parent)
                and resume_media_title(media, media.parent) != media.name):
            return _read_title(media.parent / TITLE_METADATA)
        if _candidate_directory(media.parent):
            return _read_title(candidate_title_path(media))
    except OSError:
        pass
    return None


def save_candidate_title(media: Path, title: str) -> None:
    if not title or not _candidate_directory(media.parent):
        return
    path = candidate_title_path(media)
    if _read_title(path) == title:
        return
    with path.open("x", encoding="utf-8") as output:
        output.write(json.dumps(title, ensure_ascii=True) + "\n")


def remove_candidate_title(media: Path) -> None:
    path = candidate_title_path(media)
    if _candidate_directory(media.parent) and plain_download_path(path):
        path.unlink()


def safe_title_stem(title: str) -> str:
    """Preserve all legal characters, including Unicode and internal dots."""
    stem = _INVALID.sub("_", title).rstrip(" .")
    if not stem or stem in {".", ".."}:
        stem = "video"
    if _RESERVED.fullmatch(stem.split(".", 1)[0].rstrip(" ")):
        stem = "_" + stem
    return stem


def _units(value: str) -> int:
    if os.name == "nt":
        return len(value.encode("utf-16-le", "surrogatepass")) // 2
    return len(os.fsencode(value))


def fit_media_path(desired: Path, *, subtitle_suffixes=(), counter="") -> Path:
    """Fit the actual output path (and its sidecars), not a fixed title byte limit."""
    suffix = desired.suffix
    suffix_units = max(_units(item) for item in (suffix, *subtitle_suffixes))
    limit = min(255, (259 if os.name == "nt" else 4095)
                - _units(str(desired.parent.absolute())) - 1)
    budget = limit - suffix_units - _units(counter)
    if budget < 1:
        raise OSError("Output directory is too long for a media filename")
    stem = desired.stem
    if _units(stem) > budget:
        used = 0
        chars = []
        for char in stem:
            size = _units(char)
            if used + size > budget:
                break
            chars.append(char)
            used += size
        stem = "".join(chars).rstrip(" .") or "_"
    if _RESERVED.fullmatch(stem.split(".", 1)[0].rstrip(" ")):
        stem = ("_" + stem) if _units(stem) < budget else ("_" + stem[1:])
    return desired.with_name(stem + counter + suffix)
