"""Offline startup sync. Reuse a published generation or rebuild all eligible runs."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from time import perf_counter

from memory_palace_p1.storage.obsidian import ObsidianVaultStorage
from phase2.adapter.normalizer import SESSION_GAP_SECONDS, NormalizationAudit, build_chunks, normalize_runs
from phase2.adapter.provenance import ProvenanceIndex, compute_text_hash, verify_provenance
from phase2.adapter.schema import StandardMessage
from phase2.adapter.reader import SOURCE_FILES, run_directory
from phase2.eval import INDEX_META_NAME, read_jsonl
from phase2.runtime.snapshot import (
    CORPUS_FILES, CURRENT, GENERATION, LOCK, VERSIONS, Snapshot, WriterBusy,
    build_lock, canonical, check_path, new_snapshot,
)
from scripts.phase2 import build_index as full_index
from scripts.phase2 import verify_source as source


def _roots(runs_root, corpus_dir, store_root):
    roots = [Path(os.path.abspath(p)) for p in (runs_root, corpus_dir, store_root)]
    for path in roots:
        if path.drive.startswith("\\\\"):
            raise ValueError("local directories required")
    root = roots[0].resolve(strict=True)
    corpus = canonical(roots[1])
    store = full_index._store_path(roots[2], corpus)
    # Apply the same protected-root restrictions to the corpus.
    full_index._store_path(corpus, store)
    if not root.is_dir() or any(p.is_relative_to(root) or root.is_relative_to(p)
                                for p in (store, corpus)):
        raise ValueError("source and output directories must be disjoint")
    return root, corpus, store


def _check_outputs(store: Path, corpus: Path, root: Path) -> set[str]:
    """Only adopt complete legacy builds. Never mutate or clean up a legacy export."""
    for output, allowed in (
        (store, {CURRENT, LOCK, VERSIONS, *full_index.ARTIFACTS}),
        (corpus, {VERSIONS, "chunks", "incremental_state.json", *(Path(f).parts[0] for f in CORPUS_FILES)}),
    ):
        check_path(output)
        if not output.exists():
            continue
        for path in output.iterdir():
            check_path(path)
            if path.name not in allowed:
                raise ValueError("unrecognized output artifact")
            if path.name == VERSIONS:
                # An interrupted generation is inert. Do not follow links or remove it.
                for child in path.iterdir():
                    check_path(child)
                    if not GENERATION.fullmatch(child.name) or not child.is_dir():
                        raise ValueError("unrecognized generation")

    existing = full_index._owned_artifacts(store, reset=True)
    loose = [p for p in corpus.iterdir() if p.name != VERSIONS] if corpus.exists() else []
    if not existing and not loose:
        return set()
    if not existing or not loose:
        raise ValueError("unpaired legacy outputs")
    check_path(corpus / "chunks")
    for name in CORPUS_FILES:
        check_path(corpus / name)
        if name != "skipped.log" and not (corpus / name).is_file():
            raise ValueError("incomplete legacy corpus")
    if {p.name for p in (corpus / "chunks").iterdir()} != {"chunks.jsonl", "manifest.json"}:
        raise ValueError("unrecognized corpus artifacts")
    chunks = full_index.read_export(corpus)[0]
    _verify_export(store, chunks)
    runs = {run for chunk in chunks for run in chunk["run_ids"]}
    # Never reuse old per-run caches, even when the legacy metadata is intact.
    state_path = corpus / "incremental_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_bytes())
        if (not isinstance(state, dict) or state.get("schema_version") != 1
                or state.get("runs_root") != str(root) or not isinstance(state.get("runs"), dict)
                or not isinstance(state.get("memory_hashes"), dict) or not runs.issubset(state["runs"])):
            raise ValueError("unrecognized legacy state")
        runs.update(state["runs"])
    if any(not source.RUN_NAME.fullmatch(run) for run in runs):
        raise ValueError("unrecognized legacy run")
    return runs


def _fingerprint(path: Path):
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if source.is_link(before) or not stat.S_ISREG(before.st_mode):
        raise OSError("invalid run file")
    return [before.st_size, before.st_mtime_ns, before.st_ino]


def _scan(root, date_from, date_to, exclude_run):
    selected = source.select_runs(root, date_from or date.min, date_to or date.max)
    result = {}
    for run in selected:
        if run == exclude_run:
            continue
        folder = run_directory(root, run)
        result[run] = {name: _fingerprint(folder / name) for name in sorted(SOURCE_FILES)}
    return result


def _verify_export(index: Path, chunks: list[dict]) -> None:
    full_index._owned_artifacts(index, reset=True)
    meta = json.loads((index / INDEX_META_NAME).read_text(encoding="utf-8"))
    storage = ObsidianVaultStorage(index)
    if meta["chunk_count"] != len(chunks):
        raise ValueError("inconsistent chunk count")
    for ordinal, chunk in enumerate(chunks, 1):
        mid = f"chunk-{ordinal:04d}"
        item = storage.load_item(mid)
        if (not item or item.content != chunk["text"].strip()
                or item.title != full_index._title(chunk)
                or meta["memories"].get(mid) != {key: chunk[key] for key in full_index.CHUNK_FIELDS}):
            raise ValueError("index does not match corpus")


def _write_rows(path, records):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        for entry in records:
            stream.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _export(snapshot: Snapshot, messages, chunks, audit: NormalizationAudit):
    state = snapshot.state
    data = snapshot.data
    (data / "chunks").mkdir()
    manifest = {
        "schema_version": 1, "chunks_file": "chunks.jsonl",
        "chunk_count": len(chunks), "message_count": len(messages),
        "turn_count": sum(chunk.turn_count for chunk in chunks),
        "session_count": len({chunk.session_id for chunk in chunks}),
        "chunk_turns": state["chunk_turns"], "session_gap_seconds": SESSION_GAP_SECONDS,
        "timestamp_timezone": "Asia/Shanghai",
    }
    counts = Counter(item["anomaly_type"] for item in audit.anomalies)
    report = {
        "run_count": len(state["runs"]), "strict_allowlist": state["strict_allowlist"],
        "message_count": len(messages), "chunk_count": len(chunks),
        "session_count": manifest["session_count"], "provenance_verified": True,
        "messages_by_channel": Counter(msg.channel for msg in messages),
        "messages_by_role": Counter(msg.speaker_role for msg in messages),
        "excluded": audit.excluded, "receipts": audit.receipts, "linkage": audit.linkage,
        "anomalies": {"total": len(audit.anomalies), "by_type": counts},
    }
    summary = {"summary": True, "total_anomalies": len(audit.anomalies),
               "normalization_anomalies": len(audit.anomalies), "by_type": counts}
    message_rows = [asdict(m) for m in messages]
    chunk_rows = [asdict(chunk) for chunk in chunks]
    _write_rows(data / "messages.jsonl", message_rows)
    _write_rows(data / "chunks" / "chunks.jsonl", chunk_rows)
    _write_rows(data / "chunks" / "manifest.json", [manifest])
    _write_rows(data / "normalization-report.json", [report])
    _write_rows(data / "skipped.log", [*audit.anomalies, summary])
    items = full_index._build_store(snapshot.index, chunk_rows, state["chunk_turns"])
    if (read_jsonl(data / "messages.jsonl") != message_rows
            or read_jsonl(data / "chunks" / "chunks.jsonl") != chunk_rows
            or read_jsonl(data / "chunks" / "manifest.json") != [manifest]):
        raise ValueError("corpus write verification failed")
    _verify_export(snapshot.index, chunk_rows)
    return items


def _sync(root, corpus, store, date_from, date_to, exclude_run, strict, chunk_turns, force,
          private_peer, history, workspace_markdown):
    owner = sha256(private_peer.encode()).hexdigest() if private_peer else None
    history_stamp = _fingerprint(history) if history else None
    if history and not history_stamp:
        raise ValueError("missing personal history")
    # Running with --force-rebuild explicitly replaces a stale or broken baseline.
    for folder in (store, corpus):
        check_path(folder / VERSIONS)
    current = full_index.baseline(store, force)
    old = {}
    legacy_runs = set()
    if current and not force:
        if current.corpus != corpus:
            raise ValueError("corpus changed; use --force-rebuild")
        old = current.watermarks()
        if old.get("owner") != owner or old.get("history_file") != (str(history) if history else None):
            raise ValueError("personal profile changed; use a separate index")
        if old.get("runs_root") and Path(old["runs_root"]) != root:
            raise ValueError("source root changed; use --force-rebuild")
    if not current:
        legacy_runs = _check_outputs(store, corpus, root)
    runs = _scan(root, date_from, date_to, exclude_run)
    previous = set(old.get("runs", {})) if current else legacy_runs
    missing = previous.difference(runs, {exclude_run})
    # Admit individual removed folders, but never a narrower filter, loss
    # of more than half the historical scope, or a completely empty tree.
    if (not force and missing and (not runs or len(missing) * 2 > len(previous)
                     or any((root / name).exists() for name in missing))):
        raise ValueError("source scope unexpectedly shrank")
    for name in previous.intersection(runs):
        if any(fp and not runs[name].get(file) for file, fp in old.get("runs", {}).get(name, {}).items()):
            raise OSError("a previously indexed source file disappeared")

    from phase2.runtime.workspace_notes import collect_notes
    notes = collect_notes(workspace_markdown)
    state = {
        "workspace_files": {key: note[0] for key, note in notes.items()},
        "calendar_version": 1,
        "owner": owner, "history_file": str(history) if history else None, "history_stamp": history_stamp,
        "runs_root": str(root), "runs": runs, "strict_allowlist": strict, "chunk_turns": chunk_turns,
        "folder_date_from": date_from.isoformat() if date_from else None,
        "folder_date_to": date_to.isoformat() if date_to else None,
    }
    unchanged = (current and current.database.is_file() and not force
                 and all(old.get(key) == value for key, value in state.items()))
    if unchanged:
        return {"status": "up_to_date", "dirty_runs": [], "removed_runs": [],
                "run_count": len(runs), "reused_runs": len(runs),
                "message_count": old["message_count"], "chunk_count": old["chunk_count"],
                "written_memories": 0, "unchanged_memories": old["chunk_count"], "deleted_memories": 0}

    audit = NormalizationAudit()
    messages = normalize_runs(root, list(runs), audit=audit, strict_allowlist=strict, private_peer=private_peer)
    if any(e["anomaly_type"] == "source_read_error" or
           (e["anomaly_type"] == "missing_optional_file" and runs[e["run_id"]][e["source_file"]])
           for e in audit.anomalies):
        raise OSError("source read failed")
    if not force and not messages and previous - {exclude_run} and (old.get("message_count") or legacy_runs):
        raise ValueError("refusing to publish an unexpectedly empty corpus")
    live = messages
    if history:
        # A frozen, previously normalized archive precedes the live run range.
        earlier = [StandardMessage(**m) for m in read_jsonl(history)]
        if (not earlier or _fingerprint(history) != history_stamp
                or any(m.run_id in runs or m.text_hash != compute_text_hash(m.content_clean) for m in earlier)):
            raise ValueError("invalid or overlapping personal history")
        messages = earlier + messages
    chunks = build_chunks(messages, chunk_turns)
    if history:
        refs = ProvenanceIndex(messages)
        for chunk in chunks:
            refs.lookup_chunk(chunk)
    if (len({c.chunk_id for c in chunks}) != len(chunks)
            or not verify_provenance(root, live, [] if history else chunks)):
        raise ValueError("invalid corpus provenance")
    state.update(message_count=len(messages), chunk_count=len(chunks))
    candidate = new_snapshot(store, corpus, state)
    items = _export(candidate, messages, chunks, audit)
    if _scan(root, date_from, date_to, exclude_run) != runs:
        raise OSError("source changed during rebuild")
    candidate.publish(items, current, notes=notes)
    return {"status": "rebuilt", "run_count": len(runs), "reused_runs": 0,
            "message_count": len(messages), "chunk_count": len(chunks),
            "written_memories": len(chunks), "unchanged_memories": 0, "deleted_memories": 0,
            "removed_runs": sorted(missing), "dirty_runs": sorted(
                run for run in runs if old.get("runs", {}).get(run) != runs[run])}


def sync_incremental_index(
    runs_root: str | Path, corpus_dir: str | Path, store_root: str | Path, *,
    folder_date_from: date | None = None, folder_date_to: date | None = None,
    exclude_run: str | None = None, strict_allowlist: bool = True, chunk_turns: int = 3,
    state_path: str | Path | None = None, force_rebuild: bool = False,
    private_peer: str | None = None, history_messages: Path | None = None,
    workspace_markdown: dict | None = None,
) -> dict:
    """Scan source metadata once when unchanged. Recheck only after a rebuild."""
    started = perf_counter()
    if private_peer is not None and (not isinstance(private_peer, str) or not private_peer.startswith("private:")
                                     or not private_peer[8:].strip()):
        raise ValueError("invalid personal peer")
    if workspace_markdown and not private_peer:
        raise ValueError("workspace notes require a private owner")
    if history_messages is not None and (not private_peer or not history_messages.is_absolute()):
        raise ValueError("invalid personal history")
    if (state_path is not None or type(force_rebuild) is not bool or type(chunk_turns) is not int or chunk_turns < 1
            or type(strict_allowlist) is not bool
            or (exclude_run is not None and not source.RUN_NAME.fullmatch(exclude_run))):
        raise ValueError("invalid startup sync configuration")
    root, corpus, store = _roots(runs_root, corpus_dir, store_root)
    # Never create even the persistent lock inside an unrelated legacy vault.
    # Once the lock exists, validate under it to avoid racing a manual builder.
    if not (store / LOCK).exists():
        _check_outputs(store, corpus, root)
    store.mkdir(parents=True, exist_ok=True)
    try:
        with build_lock(store):
            result = _sync(root, corpus, store, folder_date_from, folder_date_to, exclude_run,
                           strict_allowlist, chunk_turns, force_rebuild, private_peer, history_messages,
                           workspace_markdown)
    except WriterBusy:
        result = {"status": "skipped_locked"}
    return {**result, "elapsed_ms": round((perf_counter() - started) * 1000, 2)}
