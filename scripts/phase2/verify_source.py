"""Capture bounded file hashes and verify that a run source is append-only."""

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath


RUN_NAME = re.compile(r"r-([0-9]{8})-[0-9]{6}-[A-Za-z0-9]+")
DATE_TEXT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
SHA256_TEXT = re.compile(r"[a-f0-9]{64}")
CHUNK_SIZE = 1024 * 1024
SENSITIVE_PATTERNS = {
    "openai_api_key": re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]+"),
    "google_api_key": re.compile(r"AIza[A-Za-z0-9_-]+"),
    "github_token": re.compile(r"ghp_[A-Za-z0-9_]+"),
    "aws_access_key": re.compile(r"AKIA[A-Z0-9]+"),
    "bearer": re.compile(r"\bBearer\s+\S+", re.IGNORECASE),
    "cookie": re.compile(r"\b(?:Set-Cookie|Cookie)\s*[:=]\s*\S+", re.IGNORECASE),
    "oauth_callback": re.compile(
        r"(?:^|[^\w])(?:code|access_token|refresh_token|id_token)\s*=\s*[^\s&#]+",
        re.IGNORECASE,
    ),
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
}


def sensitive_types(text):
    return {kind for kind, pattern in SENSITIVE_PATTERNS.items() if pattern.search(text)}


def audit_path(relative):
    """Preserve ordinary file names and mask names that contain credentials."""
    return "/".join(
        "<redacted:" + hashlib.sha256(part.encode("utf-8", "surrogatepass")).hexdigest() + ">"
        if sensitive_types(part) else part
        for part in relative.parts
    )


@dataclass(frozen=True)
class SourceFile:
    path: Path
    size_bytes: int
    mtime_ns: int


class ShortReadError(OSError):
    """A file ended before its recorded byte limit."""


def folder_date(text):
    if not DATE_TEXT.fullmatch(text):
        raise ValueError("folder dates must use YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError("invalid calendar date") from None


def add_scope_arguments(parser):
    parser.add_argument("--runs-root", required=True, type=Path)
    parser.add_argument("--folder-date-from", required=True, type=folder_date)
    parser.add_argument("--folder-date-to", required=True, type=folder_date)


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def select_runs(runs_root, date_from, date_to):
    if date_from > date_to:
        raise ValueError("folder-date-from must be on or before folder-date-to")
    runs = {}
    for path in sorted(runs_root.iterdir(), key=lambda child: child.name):
        match = RUN_NAME.fullmatch(path.name)
        if match is None:
            continue
        digits = match[1]
        try:
            check_date = date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        except ValueError:
            continue
        if date_from <= check_date <= date_to:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode) and not is_link(info):
                runs[path.name] = check_date
    return runs


def inventory(runs_root, runs):
    """Index regular files without following symlinks or Windows reparse points."""
    files = {}
    directories = [runs_root / run for run in reversed(runs)]
    while directories:
        directory = directories.pop()
        try:
            info = directory.lstat()
            children = sorted(directory.iterdir()) if not is_link(info) else []
        except (FileNotFoundError, NotADirectoryError):
            continue
        for path in children:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if is_link(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                directories.append(path)
            elif stat.S_ISREG(info.st_mode):
                rel_path = audit_path(path.relative_to(runs_root))
                files[rel_path] = SourceFile(path, info.st_size, info.st_mtime_ns)
    return dict(sorted(files.items()))


def bounded_chunks(stream, length):
    while length:
        chunk = stream.read(min(length, CHUNK_SIZE))
        if not chunk:
            raise ShortReadError
        length -= len(chunk)
        yield chunk


def bounded_hashes(path, length, prefix_size=None):
    """Read exactly length bytes, optionally hashing a shorter prefix in the same pass."""
    if prefix_size is not None and not 0 <= prefix_size <= length:
        raise ValueError("prefix must fit inside the file extent")
    digest = hashlib.sha256()
    prefix = None
    with path.open("rb", buffering=0) as stream:
        if prefix_size is not None:
            for chunk in bounded_chunks(stream, prefix_size):
                digest.update(chunk)
            prefix = digest.hexdigest()
            length -= prefix_size
        for chunk in bounded_chunks(stream, length):
            digest.update(chunk)
    return digest.hexdigest(), prefix


def snapshot_inventory(files, date_from, date_to, before=None):
    previous = {entry["rel_path"]: entry for entry in before["files"]} if before else {}
    entries = []
    for rel_path, source in files.items():
        entry = {
            "rel_path": rel_path,
            "size_bytes": source.size_bytes,
            "mtime_ns": source.mtime_ns,
            "sha256": None,
        }
        prior = previous.get(rel_path)
        prefix_size = prior["size_bytes"] if prior and prior["size_bytes"] < source.size_bytes else None
        try:
            entry["sha256"], prefix = bounded_hashes(source.path, source.size_bytes, prefix_size)
            if prefix is not None:
                entry["before_prefix"] = {"size_bytes": prefix_size, "sha256": prefix}
        except ShortReadError:
            entry["read_error"] = "short_read_at_snapshot"
        except OSError:
            entry["read_error"] = "unreadable_at_snapshot"
        entries.append(entry)
    return {
        "folder_date_from": date_from.isoformat(),
        "folder_date_to": date_to.isoformat(),
        "files": entries,
    }


def capture_snapshot(runs_root, date_from, date_to, before=None):
    """Capture all regular files in the date range, optionally retaining prior prefixes."""
    runs_root = Path(runs_root).resolve(strict=True)
    runs = select_runs(runs_root, date_from, date_to)
    return snapshot_inventory(inventory(runs_root, runs), date_from, date_to, before)


def _snapshot_entries(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("files"), list):
        raise ValueError("snapshot must contain a files list")
    entries = {}
    for entry in snapshot["files"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid snapshot file entry")
        rel_path = entry.get("rel_path")
        size = entry.get("size_bytes")
        digest = entry.get("sha256")
        if (
            not isinstance(rel_path, str)
            or not rel_path
            or rel_path in entries
            or type(size) is not int
            or size < 0
            or (digest is not None and (not isinstance(digest, str) or not SHA256_TEXT.fullmatch(digest)))
        ):
            raise ValueError("invalid snapshot file entry")
        entries[rel_path] = entry
    return entries


def _compare_file(old, new, live_source):
    if new is None:
        return "failed", "file_disappeared"
    if new["size_bytes"] < old["size_bytes"]:
        return "failed", "file_shrank"
    if old.get("sha256") is None:
        return "failed", "before_snapshot_unreadable"
    if new.get("sha256") is None:
        return "failed", "after_snapshot_unreadable"
    if new["size_bytes"] == old["size_bytes"]:
        if new["sha256"] == old["sha256"]:
            return "unchanged", None
        return "failed", "prefix_sha256_changed"

    proof = new.get("before_prefix")
    if isinstance(proof, dict) and proof.get("size_bytes") == old["size_bytes"]:
        prefix = proof.get("sha256")
    elif live_source is not None:
        try:
            full, prefix = bounded_hashes(live_source.path, new["size_bytes"], old["size_bytes"])
        except OSError:
            return "failed", "after_snapshot_bytes_unreadable"
        # An independent after snapshot only proves the prefix if we can still
        # read the exact bytes it represents. Further appends are harmless.
        if full != new["sha256"]:
            return "failed", "after_snapshot_bytes_changed"
    else:
        return "failed", "after_prefix_unavailable"
    if prefix != old["sha256"]:
        return "failed", "prefix_sha256_changed"
    return "appended", None


def verify_snapshots(before, after, live_files=None):
    """Compare snapshots without relying on mtime; live files can supply missing proofs."""
    old_files = _snapshot_entries(before)
    new_files = _snapshot_entries(after)
    if any(before.get(key) != after.get(key) for key in ("folder_date_from", "folder_date_to")):
        raise ValueError("snapshot date ranges differ")
    added = sorted(audit_path(PurePosixPath(path)) for path in new_files.keys() - old_files.keys())
    results = []
    for path in sorted(old_files):
        old = old_files[path]
        new = new_files.get(path)
        source = live_files.get(path) if live_files is not None else None
        status, reason = _compare_file(old, new, source)
        entry = {"rel_path": audit_path(PurePosixPath(path)), "status": status}
        if reason:
            entry["reason"] = reason
        if status == "appended":
            entry["appended_bytes"] = new["size_bytes"] - old["size_bytes"]
        results.append(entry)
    return {
        "ok": all(entry["status"] != "failed" for entry in results),
        "files": results,
        "added_files": added,
    }


def outside_source(path, runs_root):
    """Reject output paths inside either the lexical or resolved source tree."""
    absolute = Path(os.path.abspath(path))
    resolved = absolute.resolve()
    if absolute.is_relative_to(runs_root) or resolved.is_relative_to(runs_root):
        raise ValueError("output must be outside runs-root")
    return resolved


def write_text(path, chunks):
    """Replace an output atomically without opening any existing file for writing."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as stream:
            temp_path = Path(stream.name)
            stream.writelines(chunks)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, (json.dumps(value, indent=2, sort_keys=True) + "\n",))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_scope_arguments(parser)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--verify-before", type=Path)
    parser.add_argument("--verify-after", type=Path)
    args = parser.parse_args(argv)
    if bool(args.snapshot) == bool(args.verify_before or args.verify_after):
        parser.error("use either --snapshot or --verify-before and --verify-after")
    if not args.snapshot and not (args.verify_before and args.verify_after):
        parser.error("verification requires both snapshot paths")
    try:
        root = args.runs_root.resolve(strict=True)
        if args.snapshot:
            outside_source(args.snapshot, root)
            output = outside_source(args.snapshot.parent, root) / args.snapshot.name
            snapshot = capture_snapshot(root, args.folder_date_from, args.folder_date_to)
            output.parent.mkdir(parents=True, exist_ok=True)
            write_json(output, snapshot)
            return int(any(entry["sha256"] is None for entry in snapshot["files"]))

        with args.verify_before.open(encoding="utf-8") as stream:
            before = json.load(stream)
        with args.verify_after.open(encoding="utf-8") as stream:
            after = json.load(stream)
        runs = select_runs(root, args.folder_date_from, args.folder_date_to)
        result = verify_snapshots(before, after, inventory(root, runs))
    except (ValueError, OSError, RuntimeError):
        parser.exit(2, "verify_source: invalid or inaccessible input/output\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
