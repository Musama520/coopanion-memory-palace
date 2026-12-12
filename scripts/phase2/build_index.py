"""Import Phase 2 dialogue chunks into an isolated Phase 1 Obsidian index."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


REPO = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path[:0] = [str(REPO), str(REPO / "src")]

from memory_palace_p1.models import MemoryItem
from memory_palace_p1.storage.obsidian import ObsidianVaultStorage
from phase2.runtime.snapshot import (
    CORPUS_FILES, GENERATION, VERSIONS, Snapshot, build_lock, canonical,
    check_path as _check_no_links, current_snapshot, new_snapshot,
)

from phase2.eval import INDEX_META_NAME, read_jsonl


ARTIFACTS = ("memories", "Index.md", INDEX_META_NAME)
ARCHIVE_BASE = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
PENDING_ROOT = Path(
    os.environ.get("MP_P2_ARCHIVE_ROOT") or (ARCHIVE_BASE / "Memory-Palace-Lite" / "phase2" / "archive")
)
CHUNK_FIELDS = ("chunk_id", "session_id", "run_ids", "local_dates", "channels", "start_ts_utc",
                "end_ts_utc", "turn_count", "msg_uids", "source_refs")


def _path_stat(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _store_path(store_root: Path, corpus: Path) -> Path:
    root = Path(os.path.abspath(store_root))
    if root.drive.startswith("\\\\"):
        raise ValueError(f"unsafe store root: {root}")
    root = canonical(root)
    protected = ("src", "eval", "samples", "docs", "tests", "phase2", "scripts", "patches", "config", ".git")
    home = Path.home()
    if (root == Path(root.anchor) or root in (REPO, *REPO.parents, home, *home.parents, ARCHIVE_BASE)
            or any(root.is_relative_to(REPO / folder) for folder in protected)
            or corpus.is_relative_to(root) or root.is_relative_to(corpus)):
        raise ValueError(f"unsafe store root: {root}")
    return root


def _owned_artifacts(root: Path, reset: bool) -> list[str]:
    existing = [name for name in ARTIFACTS if _path_stat(root / name) is not None]
    if not existing:
        return []
    if not reset:
        raise ValueError("store artifacts already exist; use --reset-phase2-only to rebuild")
    if tuple(existing) != ARTIFACTS:
        raise ValueError("refusing to reset an incomplete or unmarked Phase 2 index")
    for name in existing:
        _check_no_links(root / name)
    if not ((root / "memories").is_dir() and (root / "Index.md").is_file()
            and (root / INDEX_META_NAME).is_file()):
        raise ValueError("invalid Phase 2 store artifacts")
    with (root / INDEX_META_NAME).open(encoding="utf-8") as stream:
        meta = json.load(stream)
    owned = meta.get("memories") if isinstance(meta, dict) else None
    if (not isinstance(owned, dict) or meta.get("backend") != "phase1"
            or meta.get("chunk_count") != len(owned)
            or any(not re.fullmatch(r"chunk-[0-9]{4,59}", mid)
                   or not isinstance(rec, dict) or not rec.get("chunk_id")
                   for mid, rec in owned.items())):
        raise ValueError("invalid Phase 2 ownership metadata")
    files = list((root / "memories").iterdir())
    if {path.name for path in files} != {f"{mid}.md" for mid in owned}:
        raise ValueError("refusing to reset a memories directory with untracked or missing files")
    for path in files:
        _check_no_links(path)
        if not path.is_file():
            raise ValueError(f"invalid Phase 2 memory file: {path}")
    for mid, record in owned.items():
        item = ObsidianVaultStorage(root).load_item(mid)
        if (not item or item.memory_id != mid or item.dedup_key != record["chunk_id"]
                or item.source_slices != record.get("msg_uids")):
            raise ValueError("Phase 2 ownership metadata does not match the memory files")
    return existing


def _title(chunk: dict) -> str:
    snippet = next((line.strip() for line in chunk["text"].splitlines() if line.strip()), "")
    snippet = re.sub(r"^\[[^\]]+\]\s*(?:用户|助手):\s*", "", snippet)
    prefix = " ".join([", ".join(chunk["local_dates"]), "/".join(chunk["channels"])]).strip()
    title = " — ".join(part for part in (prefix, snippet) if part)
    title = " ".join(title.translate(str.maketrans("|[]", "｜［］")).split())
    return title[:110] or "Dialogue"


def _build_store(stage: Path, chunks: list[dict], chunk_turns: int) -> list[MemoryItem]:
    storage = ObsidianVaultStorage(stage)
    storage.ensure_dirs()
    items = []
    owned = {}
    for ordinal, chunk in enumerate(chunks, 1):
        if not isinstance(chunk["end_ts_utc"], str) or not chunk["end_ts_utc"].strip():
            raise ValueError("chunk end_ts_utc must be a nonempty string")
        memory_id = f"chunk-{ordinal:04d}"
        owned[memory_id] = {key: chunk[key] for key in CHUNK_FIELDS}
        item = MemoryItem(memory_id=memory_id, title=_title(chunk), content=chunk["text"].strip(),
                          updated_at=chunk["end_ts_utc"],
                          tags=list(dict.fromkeys([*chunk["local_dates"], *chunk["channels"], "phase2"])),
                          source_slices=chunk["msg_uids"], dedup_key=chunk["chunk_id"])
        items.append(item)
        storage.save_item(item)
    storage.write_index(items)
    meta = {"backend": "phase1", "chunk_count": len(chunks), "chunk_turns": chunk_turns,
            "llm_api_calls": 0, "embedding_api_calls": 0, "memories": owned}
    (stage / INDEX_META_NAME).write_text(json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
    return items


def _publish(stage: Path, root: Path, existing: list[str], archive: Path | None) -> None:
    moved = []
    published = []
    try:
        if archive is not None:
            archive.mkdir(parents=True)
            for name in existing:
                (root / name).rename(archive / name)
                moved.append(name)
        for name in ARTIFACTS:
            (stage / name).rename(root / name)
            published.append(name)
        if archive is not None:
            manifest = [{"original_path": str(root / name), "pending_deletion_path": str(archive / name),
                         "reason": "--reset-phase2-only replaced the previous Phase 2 index"} for name in moved]
            (archive / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8")
    except OSError:
        for name in reversed(published):
            (root / name).rename(stage / name)
        for name in moved:
            (archive / name).rename(root / name)
        raise


def baseline(store: Path, recover: bool):
    versions = store / VERSIONS
    _check_no_links(versions)
    try:
        snapshot = current_snapshot(store)
    except ValueError:
        if not recover or not versions.is_dir():
            raise
        snapshot = None
    if snapshot or not versions.is_dir():
        return snapshot
    # An interrupted first build still has CURRENT.next. Keep the latest completed
    # generation for rollback if the user explicitly recovers a missing pointer.
    completed = [d for d in versions.iterdir() if GENERATION.fullmatch(d.name)
                 and (d / "sync.json").is_file() and not (d / "CURRENT.next").exists()]
    if not completed:
        return None
    if not recover:
        raise ValueError("missing CURRENT; use --force-rebuild")
    last = max(completed, key=lambda d: d.stat().st_mtime_ns)
    info = json.loads((last / "sync.json").read_bytes())
    return Snapshot(store, Path(info["corpus"]), last.name, info)


def read_export(corpus: Path):
    """Only the offline importer reconstructs chunks to validate loose exports."""
    from dataclasses import asdict
    from phase2.adapter.normalizer import build_chunks
    from phase2.adapter.schema import StandardMessage
    _check_no_links(corpus / "chunks")
    for name in CORPUS_FILES:
        _check_no_links(corpus / name)
    manifest = json.loads((corpus / "chunks" / "manifest.json").read_bytes())
    messages = [StandardMessage(**row) for row in read_jsonl(corpus / "messages.jsonl")]
    chunks = read_jsonl(corpus / "chunks" / "chunks.jsonl")
    if chunks != [asdict(c) for c in build_chunks(messages, manifest["chunk_turns"])]:
        raise ValueError("messages and chunks differ")
    return chunks, len(messages), manifest["chunk_turns"]


def build_index(corpus: Path, store_root: Path, *, reset_phase2_only: bool = False,
                pending_root: Path = PENDING_ROOT) -> Path | None:
    corpus = canonical(corpus)
    root = _store_path(store_root, corpus)
    root.mkdir(parents=True, exist_ok=True)
    with build_lock(root):
        current = baseline(root, reset_phase2_only)
        if current and not reset_phase2_only:
            raise ValueError("store exists; use --reset-phase2-only")
        # The evaluation CLI also accepts standalone chunks with no message corpus.
        if not current and not (corpus / "messages.jsonl").is_file():
            if (root / VERSIONS).exists():
                raise ValueError("recovery requires a complete corpus")
            return _build_legacy(corpus, root, reset_phase2_only, pending_root)
        if not current:
            _owned_artifacts(root, reset_phase2_only)

        # Always prefer the requested loose export, even under the same root.
        source = corpus
        if current and current.corpus == corpus and not (source / "messages.jsonl").exists():
            source = current.data
        chunks, count, turns = read_export(source)
        state = {"chunk_turns": turns, "message_count": count, "chunk_count": len(chunks), "runs": {}}
        replacement = new_snapshot(root, corpus, state)
        (replacement.data / "chunks").mkdir()
        for name in CORPUS_FILES:
            if name in {"normalization-report.json", "skipped.log"} and not (source / name).exists():
                continue
            copyfile(source / name, replacement.data / name)
        items = _build_store(replacement.index, chunks, turns)
        replacement.publish(items, current)
        return current.index if current else None


def _build_legacy(corpus: Path, root: Path, reset_phase2_only: bool, pending_root: Path) -> Path | None:
    _check_no_links(corpus / "chunks" / "chunks.jsonl")
    _check_no_links(corpus / "chunks" / "manifest.json")
    chunks = read_jsonl(corpus / "chunks" / "chunks.jsonl")
    chunk_ids = [chunk["chunk_id"] for chunk in chunks]
    if (any(not isinstance(value, str) or not value.strip() for value in chunk_ids)
            or len(set(chunk_ids)) != len(chunk_ids)):
        raise ValueError("chunk IDs must be nonempty and unique")
    manifest = corpus / "chunks" / "manifest.json"
    chunk_turns = 3
    if manifest.is_file():
        with manifest.open(encoding="utf-8") as stream:
            chunk_turns = json.load(stream)["chunk_turns"]
        if type(chunk_turns) is not int or chunk_turns < 1:
            raise ValueError("corpus chunk_turns must be a positive integer")

    existing = _owned_artifacts(root, reset_phase2_only)
    archive = None
    if existing:
        if not pending_root.is_absolute():
            raise ValueError("reset requires an absolute pending-deletion directory")
        _check_no_links(pending_root)
        if (pending_root.is_relative_to(root) or root.is_relative_to(pending_root)
                or pending_root.is_relative_to(corpus)):
            raise ValueError("pending-deletion directory overlaps the store or corpus")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive = pending_root / f"{stamp}-{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix=".phase2-build-", dir=root) as staging:
        stage = Path(staging)
        _build_store(stage, chunks, chunk_turns)
        _publish(stage, root, existing, archive)
    return archive


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--store-root", type=Path, required=True)
    parser.add_argument("--backend", choices=("phase1",), default="phase1")
    parser.add_argument("--reset-phase2-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        archive = build_index(args.corpus, args.store_root, reset_phase2_only=args.reset_phase2_only,
                              pending_root=PENDING_ROOT)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(2, f"build_index: {exc}\n")
    if archive is not None:
        print(f"Previous Phase 2 index retained at {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
