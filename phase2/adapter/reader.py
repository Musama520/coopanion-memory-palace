"""Read complete JSONL records from a bounded, read-only file view."""

import os
import stat
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from scripts.phase2 import scan_runs, verify_source


SOURCE_FILES = frozenset(("events.jsonl", "toolcalls.jsonl", "transcript.jsonl"))


@dataclass(frozen=True)
class SourceRow:
    run_id: str
    source_file: str
    source_line: int
    data: dict


def skip_anomaly(_run, _file, _line, _kind, _field=None):
    pass


def run_directory(root, run_id):
    """Return a direct, non-linked run directory, or raise for invalid scope."""
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("invalid run directory name")
    path = Path(root) / run_id
    info = path.lstat()
    if verify_source.is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("invalid run directory")
    return path


def _same_view(initial, current):
    return (
        stat.S_ISREG(current.st_mode)
        and not verify_source.is_link(current)
        and os.path.samestat(initial, current)
        and initial.st_size == current.st_size
        and initial.st_mtime_ns == current.st_mtime_ns
    )


def read_jsonl(root, run_id, filename, anomaly=skip_anomaly):
    """Read only the opening extent. Exhaust the iterator and reject audited read errors before publishing."""
    if filename not in SOURCE_FILES:
        raise ValueError("unexpected source file")
    relative = f"{run_id}/{filename}"
    path = run_directory(root, run_id) / filename
    line = 0
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            anomaly(run_id, filename, None, "missing_optional_file")
            return
        if verify_source.is_link(info) or not stat.S_ISREG(info.st_mode):
            raise OSError("invalid source file")

        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise OSError("source file changed before opening")
            remaining = info.st_size
            while remaining:
                raw = stream.readline(remaining)
                line += 1
                if not raw:
                    raise OSError("source file shrank during reading")
                remaining -= len(raw)
                if not raw.endswith(b"\n"):
                    if remaining:
                        raise OSError("short source read")
                    anomaly(run_id, filename, line, "pending_unterminated_tail")
                    break
                try:
                    encoding = "utf-8-sig" if line == 1 else "utf-8"
                    record = scan_runs.decode_json(raw.decode(encoding))
                except (ValueError, RecursionError):
                    anomaly(run_id, filename, line, "corrupt_json")
                    continue
                if not isinstance(record, dict):
                    anomaly(run_id, filename, line, "non_object_json")
                    continue
                yield SourceRow(run_id, relative, line, record)

            # The open handle can still point at an old file after a path replacement.
            if not _same_view(info, os.fstat(stream.fileno())) or not _same_view(info, path.lstat()):
                raise OSError("source file changed during reading")
    except OSError:
        anomaly(run_id, filename, line or None, "source_read_error")


def parse_timestamp(value):
    """Return canonical UTC text and the Asia/Shanghai calendar date."""
    parsed = scan_runs.timestamp_json(scan_runs.timestamp(value))
    return parsed["utc"], parsed["local_date"]


def shanghai_minute(instant):
    """Format a UTC datetime with the same historical offsets as the scan."""
    if instant < scan_runs.SHANGHAI_STANDARD_TIME:
        offset = timedelta(hours=8, minutes=5, seconds=43)
    elif any(start <= instant < end for start, end in scan_runs.SHANGHAI_DAYLIGHT_PERIODS):
        offset = timedelta(hours=9)
    else:
        offset = timedelta(hours=8)
    return (instant + offset).isoformat(sep=" ", timespec="minutes")[:16]
