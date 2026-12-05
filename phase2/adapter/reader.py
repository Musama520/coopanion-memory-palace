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


def read_jsonl(root, run_id, filename, anomaly=skip_anomaly):
    """Yield valid object records with their one-based physical line numbers."""
    if filename not in SOURCE_FILES:
        raise ValueError("unexpected source file")
    relative = f"{run_id}/{filename}"
    path = run_directory(root, run_id) / filename
    try:
        info = path.lstat()
        if verify_source.is_link(info) or not stat.S_ISREG(info.st_mode):
            anomaly(run_id, filename, None, "source_read_error")
            return
        stream = path.open("rb")
    except FileNotFoundError:
        anomaly(run_id, filename, None, "missing_optional_file")
        return
    except OSError:
        anomaly(run_id, filename, None, "source_read_error")
        return

    with stream:
        remaining = info.st_size
        line = 0
        try:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise OSError("source file changed before opening")
            while remaining:
                raw = stream.readline(remaining)
                line += 1
                if not raw:
                    raise OSError("source file shrank during reading")
                remaining -= len(raw)
                if not raw.endswith(b"\n"):
                    kind = "source_read_error" if remaining else "pending_unterminated_tail"
                    anomaly(run_id, filename, line, kind)
                    return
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
