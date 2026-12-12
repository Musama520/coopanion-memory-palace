"""Black-box failure cases for the startup snapshot publisher. Only synthetic inputs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.phase2.test_incremental_index import RUN_A, RUN_B, RUN_C, qq_event, rows, snapshot_store
from phase2.runtime.incremental_index import sync_incremental_index
from phase2.runtime.search_bridge import search
from scripts.phase2.build_index import build_index, _build_legacy
from scripts.phase2.build_corpus import build_corpus
from phase2.runtime import incremental_index as startup
from phase2.runtime.snapshot import VERSIONS, current_snapshot


class SnapshotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="mp-snapshot-"))
        self.runs = self.work / "runs"
        self.store = self.work / "index"
        self.corpus = self.work / "corpus"
        self.current = self.store / "CURRENT"
        self.runs.mkdir()
        self.first = self.event(RUN_A, 1, "AuroraSync OLD")

    def event(self, run, cursor, text):
        path = self.runs / run / "events.jsonl"
        path.parent.mkdir()
        path.write_bytes(rows(qq_event(text, "2026-01-01T01:00:00Z", cursor=cursor)))
        return path

    def sync(self, **kw):
        return sync_incremental_index(self.runs, self.corpus, self.store, **kw)

    def query(self):
        return search({"query": "AuroraSync", "current_run_id": "other",
                      "store_root": str(self.store), "relevance_threshold": 0,
                      "corpus_messages_path": str(self.corpus / "messages.jsonl")})

    def result(self):
        res = self.query()
        self.assertTrue(res["accepted"], res)
        return len(res["retrieved_msg_uids"]), res["injected_text"]

    def test_unowned_note_is_never_unlinked(self):
        note = self.store / "memories" / "Unrelated.md"
        note.parent.mkdir(parents=True)
        note.write_bytes(b"private fixture")

        def deny_delete(path, *args, **kwargs):
            if path == note:
                self.fail("attempted to unlink an unowned note")

        with patch.object(Path, "unlink", deny_delete), self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(note.read_bytes(), b"private fixture")
        self.assertFalse(self.current.exists())
        self.assertEqual(set(self.store.iterdir()), {note.parent})

    def test_output_cannot_contain_runs(self):
        for store, corpus in [(self.work, self.work.parent / (self.work.name + "-out")),
                              (self.work.parent / (self.work.name + "-store"), self.work)]:
            with self.subTest(store=store), self.assertRaises(ValueError):
                sync_incremental_index(self.runs, corpus, store)

    def test_no_custom_state_alias(self):
        for path in (self.corpus / "messages.jsonl", self.corpus / "chunks" / "manifest.json",
                     self.store / ".phase2-build.lock", self.work / "custom.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.sync(state_path=path)
        self.assertFalse(self.current.exists())

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_windows_exclusive_read_preserves_watermark_then_recovers(self):
        import _winapi
        self.sync()
        previous = self.current.read_bytes() if self.current.exists() else None
        second = self.event(RUN_B, 2, "DeltaMarker")
        handle = _winapi.CreateFile(str(second), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            self.assertGreater(second.lstat().st_size, 0)
            with self.assertRaises(PermissionError):
                second.read_bytes()
            with self.assertRaises(OSError):
                self.sync()
            self.assertEqual(previous, self.current.read_bytes())
            self.assertEqual(self.result()[0], 1)
        finally:
            _winapi.CloseHandle(handle)
        self.assertEqual(self.sync()["message_count"], 2)
        self.assertIn("DeltaMarker", self.result()[1])

    def test_same_stat_replacement_rebuilds(self):
        self.sync()
        info = self.first.stat()
        original = self.first.read_bytes()
        self.first.rename(self.work / "saved-old")
        self.first.write_bytes(original.replace(b"OLD", b"NEW"))
        os.utime(self.first, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.first.stat().st_mtime_ns, info.st_mtime_ns)
        self.assertEqual(self.first.stat().st_size, info.st_size)
        self.assertEqual(self.sync()["status"], "rebuilt")
        count, text = self.result()
        self.assertEqual(count, 1)
        self.assertIn("NEW", text)
        self.assertNotIn("OLD", text)

    def test_excluded_duplicate_recovers_after_earlier_run_disappears(self):
        self.event(RUN_B, 1, "AuroraSync recovered")
        self.event(RUN_C, 2, "AuroraSync stable")
        self.assertEqual(self.sync()["message_count"], 2)
        (self.runs / RUN_A).rename(self.work / "removed")
        self.assertEqual(self.sync(exclude_run=RUN_B)["message_count"], 1)
        self.assertEqual(self.sync()["message_count"], 2)
        count, text = self.result()
        self.assertEqual(count, 2)
        self.assertIn("recovered", text)
        self.assertIn("stable", text)
        self.assertNotIn("OLD", text)
        ref_corpus, ref_store = self.work / "ref-corpus", self.work / "ref-store"
        build_corpus(self.runs, ref_corpus)
        build_index(ref_corpus, ref_store)
        self.assertEqual(snapshot_store(self.corpus, self.store), snapshot_store(ref_corpus, ref_store))

    def test_search_during_each_publish_sees_one_complete_generation(self):
        self.sync()
        self.event(RUN_B, 2, "DeltaMarker")
        original = os.replace
        reads = []

        def observe(src, dst):
            reads.append(self.result())
            original(src, dst)
            reads.append(self.result())

        with patch("os.replace", observe):
            self.sync()
        self.assertGreaterEqual(len(reads), 2)
        self.assertEqual(reads[0][0], 1)
        self.assertEqual(reads[-1][0], 2)
        for count, text in reads:
            self.assertIn("OLD", text)
            self.assertIn((count, "DeltaMarker" in text), ((1, False), (2, True)))

    def test_interrupted_publication_keeps_previous_and_retries(self):
        self.sync()
        self.event(RUN_B, 2, "DeltaMarker")
        old = self.result()
        original = os.replace

        def crash(src, dst):
            if Path(dst).name in ("CURRENT", "incremental_state.json"):
                raise OSError("simulated interruption")
            original(src, dst)

        with patch("os.replace", crash), self.assertRaisesRegex(OSError, "simulated interruption"):
            self.sync()
        self.assertEqual(self.result(), old)
        self.assertEqual(self.sync()["status"], "rebuilt")
        self.assertEqual(self.result()[0], 2)
        self.assertIn("DeltaMarker", self.result()[1])
        self.assertEqual(self.sync()["status"], "up_to_date")

    def test_lock_is_held_by_process_not_filename(self):
        self.store.mkdir()
        lock = self.store / ".phase2-build.lock"
        child = r"""
import os, sys
with open(sys.argv[1], "a+b") as file:
    file.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("ready", flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", child, str(lock)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                self.assertEqual(self.sync()["status"], "skipped_locked")
                with self.assertRaises(BlockingIOError):
                    build_index(self.corpus, self.store)
            finally:
                proc.communicate("\n", timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(lock.is_file())
        self.assertEqual(self.sync()["status"], "rebuilt")
        self.assertTrue(lock.is_file())

    def legacy(self):
        build_corpus(self.runs, self.corpus)
        self.store.mkdir()
        _build_legacy(self.corpus, self.store, False, self.work / "archive")

    def test_missing_pointer_never_resurrects_loose_history(self):
        build_corpus(self.runs, self.corpus)
        build_index(self.corpus, self.store)
        self.assertEqual(self.result()[0], 1)
        self.event(RUN_B, 2, "AuroraSync only in the new generation")
        self.sync()
        self.assertEqual(self.result()[0], 2)
        self.current.rename(self.work / "detached-pointer")
        self.assertEqual(self.query()["reason"], "offline_rebuild_required")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.current.exists())
        self.assertEqual(self.sync(force_rebuild=True)["message_count"], 2)
        self.assertEqual(self.result()[0], 2)

    def test_legacy_refuses_online_rebuild(self):
        self.legacy()
        with patch("phase2.adapter.normalizer.build_chunks", side_effect=AssertionError):
            self.assertEqual(self.query()["reason"], "offline_rebuild_required")
        self.assertFalse(self.current.exists())
        build_index(self.corpus, self.store, reset_phase2_only=True)
        self.assertIn("OLD", self.result()[1])

    def test_offline_check_rejects_markdown_with_stale_body(self):
        self.sync()
        snap = current_snapshot(self.store)
        self.assertIn("OLD", self.result()[1])
        self.change_body(snap.index / "memories" / "chunk-0001.md")
        # Live retrieval reads the published item, independent of Markdown exports.
        self.assertIn("OLD", self.result()[1])
        self.assertNotIn("BAD", self.result()[1])
        with self.assertRaises(ValueError):
            snap.verify()

    def change_body(self, path):
        original = path.read_bytes()
        prefix, token, tail = original.rpartition(b"OLD")
        assert token
        path.rename(self.work / ("saved-" + path.parents[1].name))
        path.write_bytes(prefix + b"BAD" + tail)

    def test_database_write_failure_keeps_published_generation(self):
        self.sync()
        old = current_snapshot(self.store)
        self.event(RUN_B, 2, "DeltaMarker")
        with patch("phase2.runtime.snapshot.build_query_index", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.sync()
        self.assertEqual(current_snapshot(self.store).generation, old.generation)
        self.assertEqual(self.result()[0], 1)
        self.assertEqual(self.sync()["status"], "rebuilt")
        self.assertEqual(self.result()[0], 2)

    def test_first_build_half_written_retried_and_no_watermark(self):
        real = startup._write_rows

        def fail_mid_write(path, rows):
            if path.name == "chunks.jsonl":
                path.write_bytes(b'{"truncated":')
                raise OSError("interrupted")
            return real(path, rows)

        with patch.object(startup, "_write_rows", fail_mid_write), self.assertRaisesRegex(OSError, "interrupted"):
            self.sync()
        self.assertFalse(self.current.exists())
        self.assertFalse(self.query()["accepted"])
        self.assertEqual(self.sync()["status"], "rebuilt")
        self.assertEqual(self.result()[0], 1)
        self.assertEqual(self.sync()["status"], "up_to_date")

    def test_run_changed_mid_sync_preserves_last_watermark(self):
        self.sync()
        before = self.current.read_bytes()
        self.event(RUN_B, 2, "DeltaMarker")
        original = startup._export

        def append_after_read(*args):
            result = original(*args)
            with self.first.open("ab") as stream:
                stream.write(rows(qq_event("AuroraSync EXTRA", "2026-01-01T01:01:00Z", cursor=3)))
            return result

        with patch.object(startup, "_export", append_after_read), self.assertRaises(OSError):
            self.sync()
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual(self.result()[0], 1)
        self.assertEqual(self.sync()["message_count"], 3)

    def test_unknown_published_note_and_source_collapse_are_preserved(self):
        self.sync()
        snap = current_snapshot(self.store)
        before = self.current.read_bytes()
        (self.runs / RUN_A).rename(self.work / "removed-run")
        with self.assertRaisesRegex(ValueError, "scope"):
            self.sync()
        self.assertIn("OLD", self.result()[1])
        (self.work / "removed-run").rename(self.runs / RUN_A)
        note = snap.index / "memories" / "Unrelated.md"
        note.write_bytes(b"handwritten note")
        with self.assertRaises(ValueError):
            snap.verify()
        self.assertEqual(self.sync()["status"], "up_to_date")
        self.assertEqual(note.read_bytes(), b"handwritten note")
        self.assertEqual(self.current.read_bytes(), before)

    def test_refuses_reparse_point_at_actual_outputs(self):
        import stat
        from types import SimpleNamespace
        self.sync()
        before = self.current.read_bytes()
        real = Path.lstat
        for leaf in (self.current, self.store / ".phase2-build.lock", self.corpus / VERSIONS,
                     self.store / VERSIONS):
            def inject(path):
                info = real(path)
                if path == leaf:
                    return SimpleNamespace(st_mode=info.st_mode,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info
            with self.subTest(leaf=leaf), patch.object(Path, "lstat", inject), self.assertRaises(ValueError):
                self.sync()
        self.assertEqual(before, self.current.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows directory junction")
    def test_real_junction_in_store_cannot_redirect_writes(self):
        import _winapi
        self.store.mkdir()
        target = self.work / "junction-target"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(self.store / VERSIONS))
        with self.assertRaisesRegex(ValueError, "linked"):
            self.sync()
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(set(self.store.iterdir()), {self.store / VERSIONS})

    def test_legacy_messages_cannot_change_under_matching_chunk_and_markdown(self):
        self.legacy()
        path = self.corpus / "messages.jsonl"
        row = json.loads(path.read_bytes())
        row["content_clean"] = "AuroraSync DIFFERENT"
        path.rename(self.work / "saved-messages")
        path.write_bytes(rows(row))
        self.assertEqual(self.query()["reason"], "offline_rebuild_required")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.current.exists())

    def test_append_after_metadata_sample_is_detected_at_next_startup(self):
        self.event(RUN_B, 2, "DeltaMarker")
        self.sync()
        previous = self.current.read_bytes()
        fingerprint = startup._fingerprint
        changed = False

        def change_an_earlier_file(path):
            nonlocal changed
            if path.parent.name == RUN_B and not changed:
                changed = True
                with self.first.open("ab") as stream:
                    stream.write(rows(qq_event("AuroraSync LATE", "2026-01-01T01:01:00Z", cursor=3)))
            return fingerprint(path)

        with patch.object(startup, "_fingerprint", change_an_earlier_file):
            self.assertEqual(self.sync()["status"], "up_to_date")
        self.assertTrue(changed)
        self.assertEqual(self.current.read_bytes(), previous)
        self.assertEqual(self.sync()["message_count"], 3)

    def test_cli_state_alias_is_refused_before_writing(self):
        cli = Path(__file__).resolve().parents[2] / "scripts" / "phase2" / "incremental_index.py"
        for target in ("messages.jsonl", "chunks/manifest.json", ".phase2-build.lock"):
            with self.subTest(target=target):
                output = self.work / "fresh-index"
                result = subprocess.run(
                    [sys.executable, "-B", str(cli), "--runs-root", str(self.runs),
                     "--corpus", str(self.corpus), "--store-root", str(output),
                     "--state-path", str((output if target.startswith(".") else self.corpus) / target)],
                    capture_output=True, timeout=15,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"--state-path", result.stderr)
                self.assertFalse(output.exists())
                self.assertFalse(self.corpus.exists())

    def test_legacy_missing_chunks_is_not_a_loose_provenance_bypass(self):
        self.legacy()
        chunks = self.corpus / "chunks" / "chunks.jsonl"
        chunks.rename(self.work / "detached-chunks")
        self.change_body(self.store / "memories" / "chunk-0001.md")
        self.assertEqual(self.query()["reason"], "offline_rebuild_required")
        self.assertFalse(self.query()["accepted"])

    def test_mid_query_publication_keeps_pinned_body_and_pointers(self):
        from phase2.runtime import search_bridge
        self.sync()
        old = self.result()
        self.event(RUN_B, 2, "DeltaMarker")
        read_pointer = search_bridge.current_snapshot
        reads = []

        def publish_after_read(*args):
            pinned = read_pointer(*args)
            reads.append(pinned.generation)
            self.assertEqual(self.sync()["status"], "rebuilt")
            return pinned

        previous = current_snapshot(self.store).generation
        with patch.object(search_bridge, "current_snapshot", publish_after_read):
            self.assertEqual(self.result(), old)
        self.assertEqual(reads, [previous])
        self.assertNotEqual(current_snapshot(self.store).generation, previous)
        self.assertEqual(self.result()[0], 2)
        self.assertIn("DeltaMarker", self.result()[1])

    def test_same_inode_same_metadata_edits_need_explicit_rebuild(self):
        self.sync()
        info = self.first.stat()
        with self.first.open("r+b") as stream:
            stream.seek(stream.read().index(b"OLD"))
            stream.write(b"NEW")
        os.utime(self.first, ns=(info.st_atime_ns, info.st_mtime_ns))
        current = self.first.stat()
        self.assertTrue(os.path.samestat(info, current))
        self.assertEqual((info.st_mtime_ns, info.st_size), (current.st_mtime_ns, current.st_size))
        self.assertEqual(self.sync()["status"], "up_to_date")
        self.assertEqual(self.sync(force_rebuild=True)["status"], "rebuilt")
        self.assertIn("NEW", self.result()[1])

    def test_unknown_legacy_state_is_not_adopted(self):
        self.legacy()
        state = self.corpus / "incremental_state.json"
        state.write_bytes(b'{"unrelated":true}')
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(state.read_bytes(), b'{"unrelated":true}')
        self.assertFalse(self.current.exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction alias")
    def test_read_and_write_through_junction_ancestor(self):
        import _winapi
        target = self.work / "local data"
        target.mkdir()
        alias = self.work / "shortcut"
        _winapi.CreateJunction(str(target), str(alias))
        self.corpus, self.store = alias / "corpus", alias / "index"
        self.sync()
        self.assertIn("OLD", self.result()[1])
        self.corpus, self.store = target / "corpus", target / "index"
        self.assertIn("OLD", self.result()[1])
        self.assertEqual(self.sync()["status"], "up_to_date")

    def test_hot_search_reads_no_exports_and_canonicalizes_path(self):
        self.sync()
        original = Path.open

        def guard(path, *args, **kwargs):
            if path.suffix in {".md", ".jsonl"} or path.name == "phase2_index_meta.json":
                self.fail(f"online read of export {path.name}")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", guard), patch("hashlib.file_digest", side_effect=AssertionError):
            self.assertIn("OLD", self.result()[1])
            self.store = self.store / ".." / self.store.name
            self.corpus = self.corpus / ".." / self.corpus.name
            self.assertIn("OLD", self.result()[1])

    def test_retention_and_explicit_date_recovery(self):
        from datetime import date
        self.event(RUN_B, 2, "AuroraSync LATER")
        history = []
        for i in range(4):
            with self.first.open("ab") as fp:
                fp.write(rows(qq_event("AuroraSync APPEND", "2026-01-01T01:03:00Z", cursor=i + 10)))
            self.assertEqual(self.sync()["status"], "rebuilt")
            history.append(current_snapshot(self.store).generation)
            for root in (self.corpus, self.store):
                self.assertEqual({d.name for d in (root / VERSIONS).iterdir()}, set(history[-2:]))
        narrowed = dict(folder_date_from=date(2026, 1, 2))
        with self.assertRaises(ValueError):
            self.sync(**narrowed)
        self.assertEqual(self.sync(force_rebuild=True, **narrowed)["message_count"], 1)
        self.assertEqual(self.sync(**narrowed)["status"], "up_to_date")
        self.assertNotIn("OLD", self.result()[1])
        self.assertIn("LATER", self.result()[1])

    def test_new_manual_corpus_replaces_published_body(self):
        self.sync()
        before = current_snapshot(self.store)
        fresh = self.work / "fresh"
        self.event(RUN_B, 2, "AuroraSync DIFFERENT")
        build_corpus(self.runs, fresh)
        build_index(fresh, self.store, reset_phase2_only=True)
        self.corpus = fresh
        self.assertIn("DIFFERENT", self.result()[1])
        self.assertNotEqual(current_snapshot(self.store).generation, before.generation)
        self.assertTrue(before.index.exists())

    def test_unchanged_startup_never_hashes_files_or_parses_exports(self):
        self.sync()
        with patch("hashlib.file_digest", side_effect=AssertionError), patch.object(
            startup, "normalize_runs", side_effect=AssertionError
        ), patch.object(startup, "_scan", wraps=startup._scan) as scan:
            self.assertEqual(self.sync()["status"], "up_to_date")
            self.assertEqual(scan.call_count, 1)
