"""Noninteractive, per-application, verified yt-dlp updates.

Existing versions stay immutable, so an already running child is never replaced.
Only official stable Windows x64 release assets with SHA-256 are accepted.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request

from src.app.paths import get_program_dir, get_runtime_bin_dir

API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
BASE = "https://github.com/yt-dlp/yt-dlp/releases/download/"
VERSION = re.compile(r"\d{4}\.\d{2}\.\d{2}(?:\.\d+)?")
DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_BYTES = 100 * 1024 * 1024
HEADERS = {"User-Agent": "ZeTer-Video-Downloader-Updater",
           "Accept": "application/vnd.github+json"}


def version_key(value):
    if not VERSION.fullmatch(str(value)):
        return ()
    return tuple(map(int, value.split(".")))


def resolve_ytdlp(root=None):
    """Select a complete published version; staging files are never executable candidates."""
    root = Path(root) if root is not None else get_program_dir()
    candidates = []
    for path in (root / "runtime-tools").glob("yt-dlp-*"):
        version = path.name.removeprefix("yt-dlp-")
        exe = path / "yt-dlp.exe"
        if version_key(version) and exe.is_file():
            candidates.append((version_key(version), exe))
    if candidates:
        return str(max(candidates, key=lambda x: x[0])[1])
    bundled = get_runtime_bin_dir() / "yt-dlp.exe"
    if bundled.is_file() and (root == get_program_dir()):
        return str(bundled)
    return "yt-dlp"


def read_version(exe):
    result = subprocess.run([str(exe), "--ignore-config", "--version"],
                            capture_output=True, text=True, timeout=12,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    value = result.stdout.strip()
    if result.returncode or not version_key(value):
        raise ValueError("yt-dlp version check failed")
    return value


def parse_latest_release(payload):
    version = payload.get("tag_name", "")
    if payload.get("draft") or payload.get("prerelease") or not version_key(version):
        raise ValueError("Not a stable yt-dlp release")
    for asset in payload.get("assets", []):
        if asset.get("name") != "yt-dlp.exe" or asset.get("state") != "uploaded":
            continue
        digest = str(asset.get("digest") or "").removeprefix("sha256:").lower()
        url = BASE + version + "/yt-dlp.exe"
        if (str(asset.get("digest", "")).startswith("sha256:") and DIGEST.fullmatch(digest)
                and asset.get("browser_download_url") == url):
            return {"version": version, "digest": digest, "url": url}
    raise ValueError("Official yt-dlp asset or SHA-256 unavailable")


def stage_release(release, root, opener=None):
    version = release["version"]
    if (not version_key(version) or not DIGEST.fullmatch(release["digest"])
            or release["url"] != BASE + version + "/yt-dlp.exe"):
        raise ValueError("Invalid yt-dlp release")
    directory = Path(root) / "runtime-tools"
    directory.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=directory))
    exe = stage / "yt-dlp.exe"
    opener = opener or urllib.request.urlopen
    digest = hashlib.sha256()
    total = 0
    deadline = time.monotonic() + 180
    try:
        with opener(urllib.request.Request(release["url"], headers=HEADERS), timeout=20) as response, exe.open("wb") as stream:
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("yt-dlp update download timed out")
                block = response.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > MAX_BYTES:
                    raise ValueError("yt-dlp update too large")
                digest.update(block)
                stream.write(block)
        if total < 1024 or digest.hexdigest() != release["digest"]:
            raise ValueError("yt-dlp SHA-256 mismatch")
        if read_version(exe) != version:
            raise ValueError("yt-dlp version mismatch")
        return (stage, version)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def discard_stage(staged):
    if staged:
        shutil.rmtree(staged[0], ignore_errors=True)


def publish_stage(staged, root):
    stage, version = staged
    destination = Path(root) / "runtime-tools" / ("yt-dlp-" + version)
    if destination.exists():
        existing = destination / "yt-dlp.exe"
        with existing.open("rb") as old, (stage / "yt-dlp.exe").open("rb") as new:
            if hashlib.file_digest(old, "sha256").digest() != hashlib.file_digest(new, "sha256").digest():
                raise ValueError("Existing yt-dlp version differs from verified release")
        discard_stage(staged)
        return existing
    os.replace(stage, destination)
    return destination / "yt-dlp.exe"


def check_latest(root, opener=None):
    opener = opener or urllib.request.urlopen
    try:
        current = read_version(resolve_ytdlp(root))
    except (OSError, ValueError, subprocess.SubprocessError):
        current = ""
    with opener(urllib.request.Request(API, headers=HEADERS), timeout=15) as response:
        payload = json.load(response)
    release = parse_latest_release(payload)
    return current, (release if version_key(current) < version_key(release["version"]) else None)
