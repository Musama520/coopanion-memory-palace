"""One immutable index/corpus generation, selected by a single atomic CURRENT record."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from phase2.eval import INDEX_META_NAME
from phase2.runtime.query_index import DATABASE, build_query_index

LOCK = ".phase2-build.lock"
VERSIONS = ".phase2-versions"
CURRENT = "CURRENT"
CORPUS_FILES = ("messages.jsonl", "chunks/chunks.jsonl", "chunks/manifest.json",
                "normalization-report.json", "skipped.log")
GENERATION = re.compile(r"[a-f0-9]{32}")


class WriterBusy(BlockingIOError):
    """Only failures obtaining the OS lock are retryable as lock contention."""


def canonical(path: Path) -> Path:
    """Both the CLI and the bridge accept drive case, .. and junction aliases."""
    return Path(os.path.normcase(str(Path(path).resolve())))


def check_path(path: Path) -> None:
    """Check only the managed entry. Ancestor junctions are valid on Windows."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("linked snapshot entry")


@contextmanager
def build_lock(store: Path):
    """The OS releases the byte lock on exit. Never remove or replace the lock file."""
    path = store / LOCK
    check_path(path)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise WriterBusy("index writer busy") from exc
        yield


def _encode(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _packet(record: dict) -> bytes:
    return _encode({"record": record, "sha256": hashlib.sha256(_encode(record)).hexdigest()})


@dataclass(frozen=True)
class Snapshot:
    store: Path
    corpus: Path
    generation: str
    state: dict

    @property
    def index(self) -> Path:
        return self.store / VERSIONS / self.generation

    @property
    def data(self) -> Path:
        return self.corpus / VERSIONS / self.generation

    @property
    def database(self) -> Path:
        return self.index / DATABASE

    def watermarks(self) -> dict:
        if self.state["schema"] == 1:
            return self.state
        return json.loads((self.index / "sync.json").read_bytes())

    def matches_owner(self, expected: str | None) -> bool:
        """Verify this exact generation before reading any personal records."""
        if expected is not None and (not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected)):
            return False
        try:
            check_path(self.index / "sync.json")
            state = self.watermarks()
            return (isinstance(state, dict) and self.state["schema"] == 2
                    and state.get("generation") == self.generation
                    and Path(state["store"]) == self.store and Path(state["corpus"]) == self.corpus
                    and state.get("owner") == expected
                    and (expected is not None or not state.get("history_file")))
        except (KeyError, TypeError, OSError, ValueError):
            return False

    def verify(self) -> str:
        """Explicit offline check. No reader or startup path computes export hashes."""
        import sqlite3
        from contextlib import closing
        from scripts.phase2.build_index import _owned_artifacts, read_export
        from memory_palace_p1.storage.obsidian import ObsidianVaultStorage
        _owned_artifacts(self.index, True)
        storage = ObsidianVaultStorage(self.index)
        chunks, count, _ = read_export(self.data)
        if len(chunks) != self.state["chunk_count"] or count != self.state["message_count"]:
            raise ValueError("chunk count mismatch")
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            if (db.execute("PRAGMA quick_check").fetchone() != ("ok",)
                    or db.execute("SELECT count(*) FROM docs").fetchone()[0] != len(chunks)):
                raise ValueError("invalid search index")
            for i, chunk in enumerate(chunks, 1):
                item = storage.load_item(f"chunk-{i:04d}")
                row = db.execute("SELECT item FROM docs WHERE id=?", (i,)).fetchone()
                if not item or item.content != chunk["text"].strip() or not row or json.loads(row[0]) != item.to_dict():
                    raise ValueError("export mismatch")
        sha = hashlib.sha256()
        paths = [self.data / name for name in CORPUS_FILES if (self.data / name).is_file()]
        paths += [self.index / name for name in ("Index.md", INDEX_META_NAME, "sync.json", DATABASE)]
        paths += sorted((self.index / "memories").glob("*.md"))
        for path in paths:
            check_path(path)
            with path.open("rb") as stream:
                sha.update(hashlib.file_digest(stream, "sha256").digest())
        return sha.hexdigest()

    def publish(self, items, previous: Snapshot | None, *, notes=None) -> None:
        """The only commit point is replacement of the small CURRENT envelope."""
        build_query_index(self.index, self.data, items, notes=notes)
        record = {"schema": 2, "generation": self.generation,
                  "previous": previous.generation if previous else None,
                  "corpus": str(self.corpus), "store": str(self.store),
                  "message_count": self.state["message_count"], "chunk_count": self.state["chunk_count"]}
        pending = self.index / "CURRENT.next"
        with pending.open("wb") as stream:
            stream.write(_packet(record))
            stream.flush()
            os.fsync(stream.fileno())
        pointer = self.store / CURRENT
        check_path(pointer)
        os.replace(pending, pointer)
        _retire(self, record["previous"])


def new_snapshot(store: Path, corpus: Path, state: dict) -> Snapshot:
    snapshot = Snapshot(store, corpus, uuid4().hex, state)
    for root in (store, corpus):
        check_path(root / VERSIONS)
    snapshot.index.mkdir(parents=True)
    (snapshot.index / "CURRENT.next").touch(exist_ok=False)
    marker = {"store": str(store), "corpus": str(corpus), "generation": snapshot.generation, **state}
    (snapshot.index / "sync.json").write_bytes(_encode(marker))
    snapshot.data.mkdir(parents=True)
    return snapshot


def current_snapshot(store: Path, corpus: Path | None = None) -> Snapshot | None:
    """Read just one pointer. The query opens its immutable database read-only."""
    store = canonical(store)
    pointer = store / CURRENT
    check_path(pointer)
    try:
        packet = json.loads(pointer.read_bytes())
    except FileNotFoundError:
        return None
    try:
        record = packet["record"]
        if (packet["sha256"] != hashlib.sha256(_encode(record)).hexdigest()
                or record["schema"] not in (1, 2) or not GENERATION.fullmatch(record["generation"])
                or canonical(Path(record["store"])) != store):
            raise ValueError("invalid CURRENT")
        root = canonical(Path(record["corpus"]))
        if corpus is not None and canonical(corpus) != root:
            raise ValueError("snapshot corpus mismatch")
        result = Snapshot(store, root, record["generation"], record)
        check_path(store / VERSIONS)
        check_path(result.index)
        check_path(result.database)
        return result
    except (TypeError, KeyError) as exc:
        raise ValueError("invalid CURRENT") from exc


def _retire(active: Snapshot, previous: str | None):
    """Move only this store's older generations to the user's recovery area."""
    import warnings
    project = Path(__file__).resolve().parents[2]
    base = next((p for p in project.parents if p.name.lower() == "local-project"), active.store.parent)
    pending = Path(os.environ.get("MP_P2_ARCHIVE_ROOT") or base / "Rubbish bin" / project.name)
    for folder in (active.store / VERSIONS).iterdir():
        if folder.name in (active.generation, previous) or not GENERATION.fullmatch(folder.name):
            continue
        try:
            check_path(folder)
            marker = folder / "sync.json"
            if marker.is_file():
                info = json.loads(marker.read_bytes())
                if info.get("generation") != folder.name or Path(info["store"]) != active.store:
                    continue
                data = Path(info["corpus"]) / VERSIONS / folder.name
            else:
                # A pre-migration generation had no sync.json. Require both exports.
                data = active.corpus / VERSIONS / folder.name
                if not (folder / INDEX_META_NAME).is_file() or not (data / "messages.jsonl").is_file():
                    continue
            check_path(data.parent)
            check_path(data)
            batch = pending / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + folder.name[:8])
            batch.mkdir(parents=True)
            moves = [(p, batch / kind / folder.name) for p, kind in ((data, "corpus"), (folder, "index"))
                     if p.is_dir()]
            manifest = [{"original_path": str(p), "pending_deletion_path": str(dest),
                         "reason": "superseded Phase 2 snapshot"} for p, dest in moves]
            (batch / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            for path, dest in moves:
                dest.parent.mkdir()
                path.rename(dest)
        except (OSError, KeyError, ValueError):
            # A Windows reader may still hold the file. Retry after the next publication.
            warnings.warn("snapshot retirement deferred", RuntimeWarning)
