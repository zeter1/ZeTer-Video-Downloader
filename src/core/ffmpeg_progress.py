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
            self.dashboard.operation_sample(seconds, speed)
            ledger = getattr(self.dashboard, "telemetry", None)
            if ledger is not None:
                try:
                    ledger.size(int(progress_fields(packet).get("total_size", "")))
                except ValueError:
                    pass
                ledger.disk()

    def close(self):
        if self.directory is not None:
            try:
                self.directory.cleanup()
            except OSError:
                pass
            self.directory = None
