"""Optional FFmpeg progress channel, separate from diagnostic stderr."""

from pathlib import Path
from tempfile import TemporaryDirectory
import math


def progress_fields(text):
    fields = {}
    last = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key] = value.strip()
            if key == "progress":
                last, fields = fields, {}
    return last

def parse_progress(text):
    """Only use a complete FFmpeg progress packet (out_time_us is microseconds)."""
    last = progress_fields(text)
    try:
        seconds = int(last.get("out_time_us", "")) / 1_000_000
    except ValueError:
        seconds = None
    speed = last.get("speed", "")
    try:
        numeric = float(speed.removesuffix("x"))
        if not math.isfinite(numeric) or numeric <= 0 or not speed.endswith("x"):
            speed = ""
    except ValueError:
        speed = ""
    return seconds, speed


class AudioProgressWatchdog:
    """Track actual media progress; repeated heartbeat packets are not progress."""

    def __init__(self, now, stall_seconds=600, leadin_seconds=0):
        self.last_movement = now
        self.stall_seconds = stall_seconds
        # A long trim can decode input before its first output sample.
        self.initial_grace = max(stall_seconds, math.ceil(leadin_seconds / 12) + 120)
        self.seconds = 0
        self.bytes_written = 0
        self.has_progress = False

    def stalled(self, now, seconds=None, bytes_written=0):
        advanced = False
        if seconds is not None and math.isfinite(seconds) and seconds > self.seconds:
            self.seconds = seconds
            advanced = True
        if bytes_written > self.bytes_written:
            self.bytes_written = bytes_written
            advanced = True
        if advanced:
            self.last_movement = now
            self.has_progress = True
        limit = self.stall_seconds if self.has_progress else self.initial_grace
        return now - self.last_movement >= limit

    @property
    def effective_limit(self):
        return self.stall_seconds if self.has_progress else self.initial_grace


def output_bytes(paths):
    size = 0
    for path in paths:
        try:
            size += Path(path).stat().st_size
        except OSError:
            pass
    return size


class AudioProgress:
    """Read FFmpeg's own progress file without interfering with communicate()."""

    def __init__(self, dashboard):
        self.dashboard = dashboard
        self.directory = None
        self.offset = 0
        self.pending = ""

    def command(self, command):
        try:
            self.directory = TemporaryDirectory(prefix="zeter-progress-")
            self.path = Path(self.directory.name) / "progress.txt"
            return [command[0], "-nostats", "-progress", str(self.path), *command[1:]]
        except OSError:
            self.close()
            return command

    def poll(self):
        if self.directory is None:
            return
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                chunk = stream.read()
                self.offset = stream.tell()
        except OSError:
            return
        self.pending += chunk.decode("ascii", errors="replace")
        # A writer may have flushed only part of a packet.
        lines = self.pending.splitlines(keepends=True)
        end = 0
        for index, line in enumerate(lines, 1):
            if line in ("progress=continue\n", "progress=end\n",
                        "progress=continue\r\n", "progress=end\r\n"):
                end = index
        if end:
            packet = "".join(lines[:end])
            seconds, speed = parse_progress(packet)
            self.pending = "".join(lines[end:])
            if self.dashboard is not None:
                self.dashboard.operation_sample(seconds, speed)
            ledger = getattr(self.dashboard, "telemetry", None)
            if ledger is not None:
                try:
                    ledger.size(int(progress_fields(packet).get("total_size", "")))
                except ValueError:
                    pass
                ledger.disk()
            return seconds

    def close(self):
        if self.directory is not None:
            try:
                self.directory.cleanup()
            except OSError:
                pass
            self.directory = None
