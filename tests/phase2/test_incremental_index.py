"""Unit and integration tests for startup incremental corpus & index syncing."""

from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


PROJECT = Path(__file__).resolve().parents[2]
if __package__ == "phase2":
    sys.modules[__package__].__path__.append(str(PROJECT / "phase2"))

from phase2.eval import INDEX_META_NAME, read_jsonl
from phase2.runtime.incremental_index import sync_incremental_index
from phase2.runtime.search_bridge import search
from phase2.runtime.snapshot import CURRENT, LOCK, build_lock, current_snapshot
from scripts.phase2 import build_corpus, build_index, verify_source


RUN_A = "r-20260101-080000-aaaa"
RUN_B = "r-20260102-080000-bbbb"
RUN_C = "r-20260103-080000-cccc"
RUN_D = "r-20260104-080000-dddd"

OFFLINE_CLI = """
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd() / 'src'))
with ExitStack() as stack:
    for target in ('urllib.request.urlopen', 'http.client.HTTPConnection.request',
                   'socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
        stack.enter_context(patch(target, side_effect=AssertionError('unexpected network call')))
    module = import_module('scripts.phase2.incremental_index')
    raise SystemExit(module.main(sys.argv[1:]))
"""


def rows(*records) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records).encode("utf-8")


def qq_event(text: str, ts: str, *, cursor: int | None = None, **fields) -> dict:
    event = {
        "source": "qqbot",
        "type": "qq.message",
        "origin": "external",
        "senderKey": "private:fixture",
        "ts": ts,
        "text": text,
        **fields,
    }
    if cursor is not None:
        event["cursor"] = cursor
    return event


def desktop_event(text: str, ts: str, *, cursor: int | None = None, **fields) -> dict:
    event = {
        "source": "desktop-pet",
        "type": "desktop-pet.message",
        "origin": "external",
        "senderKey": "desktop-pet.text",
        "ts": ts,
        "text": text,
        "meta": {"text": text},
        **fields,
    }
    if cursor is not None:
        event["cursor"] = cursor
    return event


def toolcall(tool: str, args: dict, receipt: str, ts: str, *, call_id: str) -> dict:
    return {
        "tool": tool,
        "args": args,
        "receipt": receipt,
        "ts": ts,
        "failed": False,
        "call_id": call_id,
    }


def transcript_call(call_id: str) -> dict:
    return {"kind": "item", "item": {"type": "function_call", "call_id": call_id}}


def snapshot_store(corpus_dir: Path, store_root: Path) -> dict:
    snapshot = current_snapshot(store_root, corpus_dir)
    if snapshot:
        corpus_dir, store_root = snapshot.data, snapshot.index
    memories = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted((store_root / "memories").glob("*.md"))
    }
    return {
        "messages": read_jsonl(corpus_dir / "messages.jsonl"),
        "chunks": read_jsonl(corpus_dir / "chunks" / "chunks.jsonl"),
        "manifest": json.loads((corpus_dir / "chunks" / "manifest.json").read_text(encoding="utf-8")),
        "meta": json.loads((store_root / INDEX_META_NAME).read_text(encoding="utf-8")),
        "index_md": (store_root / "Index.md").read_text(encoding="utf-8"),
        "memories": memories,
    }


class IncrementalIndexTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="mp-p2-inc-"))
        self.runs = self.work / "runs"
        self.runs.mkdir()
        self.corpus = self.work / "corpus"
        self.store = self.work / "index"
        self.archive = self.work / "archive"

    def active(self):
        snapshot = current_snapshot(self.store, self.corpus)
        self.assertIsNotNone(snapshot)
        return snapshot

    def make_run(self, name: str, *, events=b"", toolcalls=b"", transcript=b"") -> Path:
        folder = self.runs / name
        folder.mkdir(exist_ok=True)
        for filename, data in (("events", events), ("toolcalls", toolcalls), ("transcript", transcript)):
            if data is not None:
                (folder / f"{filename}.jsonl").write_bytes(data)
        return folder

    def populate_initial_two_runs(self) -> None:
        self.make_run(
            RUN_A,
            events=rows(
                qq_event(
                    "【QQ私聊 08:01 样例甲】：#1 aurorasync timeout 配置怎么定？",
                    "2026-01-01T00:01:00Z",
                    cursor=101,
                ),
                {"source": "gaming", "type": "gaming.observation", "origin": "external",
                 "ts": "2026-01-01T00:01:30Z", "text": "screen snapshot"},
                qq_event("群聊消息不可入库", "2026-01-01T00:01:40Z", senderKey="group:999", cursor=102),
            ),
            toolcalls=rows(
                toolcall(
                    "qq_send",
                    {"to": "private:fixture", "text": "aurorasync timeout 设为 73 秒并启用指数退避。"},
                    "已发送（编号 a1）到 私聊：已向 样例甲 发送 1/1 段\nmessage_id: m101",
                    "2026-01-01T00:02:00Z",
                    call_id="c-a1",
                ),
                toolcall(
                    "qq_send",
                    {"to": "group:999", "text": "群聊回复不可入库"},
                    "已发送（编号 g1）到 群聊：已向 群 发送 1/1 段\nmessage_id: m102",
                    "2026-01-01T00:02:10Z",
                    call_id="c-g1",
                ),
            ),
            transcript=rows(transcript_call("c-a1"), transcript_call("c-g1")),
        )
        self.make_run(
            RUN_B,
            events=rows(
                desktop_event("琥珀渲染输出分辨率是多少？", "2026-01-02T01:00:00Z", cursor=201),
            ),
            toolcalls=rows(
                toolcall(
                    "pet_say",
                    {"script": "【得意】琥珀渲染固定输出 300dpi。"},
                    "已开始显示",
                    "2026-01-02T01:01:00Z",
                    call_id="c-b1",
                ),
            ),
            transcript=rows(transcript_call("c-b1")),
        )

    def build_reference(self, name: str, *, date_from=None, date_to=None, chunk_turns=3) -> dict:
        ref_corpus = self.work / f"ref-{name}-corpus"
        ref_store = self.work / f"ref-{name}-store"
        build_corpus.build_corpus(
            self.runs,
            ref_corpus,
            folder_date_from=date_from,
            folder_date_to=date_to,
            chunk_turns=chunk_turns,
        )
        build_index.build_index(ref_corpus, ref_store, pending_root=self.archive)
        return snapshot_store(ref_corpus, ref_store)

    def test_cold_start_matches_full_pipeline_and_supports_reset_and_search(self):
        self.populate_initial_two_runs()
        result = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(result["status"], "rebuilt")
        self.assertEqual(result["run_count"], 2)
        self.assertEqual(result["dirty_runs"], [RUN_A, RUN_B])
        self.assertEqual(result["written_memories"], 2)
        self.assertEqual(result["deleted_memories"], 0)

        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("cold"))

        # Search bridge must query the incrementally built index directly.
        hit = search({
            "query": "之前提到的 aurorasync timeout 指数退避 配置是多少？",
            "store_root": str(self.store),
            "corpus_messages_path": str(self.corpus / "messages.jsonl"),
            "current_run_id": RUN_D,
            "relevance_threshold": 6,
            "top_k": 3,
            "max_injection_chars": 1500,
        })
        self.assertTrue(hit["ok"])
        self.assertTrue(hit["accepted"], hit)
        self.assertIn("73", hit["injected_text"])

        # Ownership metadata must stay 100% compatible with build_index --reset-phase2-only.
        previous = self.active()
        archive_path = build_index.build_index(
            self.corpus, self.store, reset_phase2_only=True, pending_root=self.archive
        )
        self.assertEqual(archive_path, previous.index)
        self.assertNotEqual(previous.generation, self.active().generation)
        previous.verify()
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("reset"))

    def test_noop_fast_path_skips_parsing_and_preserves_mtimes(self):
        self.populate_initial_two_runs()
        sync_incremental_index(self.runs, self.corpus, self.store)
        snap = self.active()
        tracked = [
            self.store / CURRENT, snap.data / "messages.jsonl", snap.index / "Index.md",
            snap.index / INDEX_META_NAME, *sorted((snap.index / "memories").glob("*.md")),
        ]
        self.assertEqual(len(tracked), 6)
        mtimes_before = {p: p.stat().st_mtime_ns for p in tracked}

        with patch("phase2.runtime.incremental_index.normalize_runs",
                   side_effect=AssertionError("fast path must not parse unchanged runs")):
            result = sync_incremental_index(self.runs, self.corpus, self.store)

        self.assertEqual(result["status"], "up_to_date")
        self.assertEqual(result["dirty_runs"], [])
        self.assertEqual(result["written_memories"], 0)
        self.assertEqual(result["deleted_memories"], 0)
        self.assertEqual({p: p.stat().st_mtime_ns for p in tracked}, mtimes_before)

    def test_new_run_reparses_all_and_keeps_previous_generation_untouched(self):
        self.populate_initial_two_runs()
        sync_incremental_index(self.runs, self.corpus, self.store)
        old_files = sorted((self.active().index / "memories").glob("*.md"))
        self.assertEqual(len(old_files), 2)
        old_mtimes = {p: p.stat().st_mtime_ns for p in old_files}

        # Add a brand-new run C in a later session.
        self.make_run(
            RUN_C,
            events=rows(
                qq_event("【QQ私聊 09:00 样例甲】：#3 sundial 交接改到哪天？", "2026-01-03T01:00:00Z", cursor=301),
            ),
            toolcalls=rows(
                toolcall(
                    "console_send",
                    {"text": "sundial 交接改到了周五下午。"},
                    "[sent]",
                    "2026-01-03T01:01:00Z",
                    call_id="c-c1",
                ),
            ),
            transcript=rows(transcript_call("c-c1")),
        )

        parsed_batches = []
        real_normalize = build_corpus.normalize_runs

        def spy_normalize(source_root, run_ids, **kwargs):
            parsed_batches.append(list(run_ids))
            return real_normalize(source_root, run_ids, **kwargs)

        with patch("phase2.runtime.incremental_index.normalize_runs", side_effect=spy_normalize):
            result = sync_incremental_index(self.runs, self.corpus, self.store)

        self.assertEqual(result["status"], "rebuilt")
        self.assertEqual(parsed_batches, [[RUN_A, RUN_B, RUN_C]])
        self.assertEqual(result["dirty_runs"], [RUN_C])
        self.assertEqual(result["reused_runs"], 0)
        self.assertEqual(result["written_memories"], 3)
        self.assertEqual(result["unchanged_memories"], 0)
        self.assertEqual(result["deleted_memories"], 0)
        self.assertEqual({p: p.stat().st_mtime_ns for p in old_files}, old_mtimes)
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("append-run"))

    def test_incremental_tail_growth_updates_last_chunk_and_preserves_cross_run_cursor_dedup(self):
        self.populate_initial_two_runs()
        sync_incremental_index(self.runs, self.corpus, self.store)
        first_chunk = self.active().index / "memories" / "chunk-0001.md"
        first_mtime = first_chunk.stat().st_mtime_ns

        # Grow RUN_B within 1800s so chunk-0002 gains a second turn, and also repeat RUN_A's cursor 101.
        run_b_events = self.runs / RUN_B / "events.jsonl"
        run_b_events.write_bytes(
            run_b_events.read_bytes()
            + rows(
                desktop_event("重复游标必须去重", "2026-01-02T01:02:00Z", cursor=101),
                desktop_event("校色配置也同步一下", "2026-01-02T01:03:00Z", cursor=202),
            )
        )
        run_b_tools = self.runs / RUN_B / "toolcalls.jsonl"
        run_b_tools.write_bytes(
            run_b_tools.read_bytes()
            + rows(
                toolcall(
                    "pet_say",
                    {"script": "【开心】已同步 sRGB 校色配置。"},
                    "已开始显示",
                    "2026-01-02T01:04:00Z",
                    call_id="c-b2",
                ),
            )
        )
        run_b_transcript = self.runs / RUN_B / "transcript.jsonl"
        run_b_transcript.write_bytes(run_b_transcript.read_bytes() + rows(transcript_call("c-b2")))

        result = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(result["status"], "rebuilt")
        self.assertEqual(result["dirty_runs"], [RUN_B])
        self.assertEqual(result["reused_runs"], 0)
        self.assertEqual(result["written_memories"], 2)
        self.assertEqual(result["unchanged_memories"], 0)
        self.assertEqual(first_chunk.stat().st_mtime_ns, first_mtime)
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("tail-grow"))
        # Ensure duplicated cursor 101 was NOT admitted into messages.jsonl.
        texts = [row["content_clean"] for row in read_jsonl(self.active().data / "messages.jsonl")]
        self.assertNotIn("重复游标必须去重", texts)

    def test_exclude_run_skips_active_startup_run_and_indexes_it_on_next_restart(self):
        self.populate_initial_two_runs()
        self.make_run(
            RUN_C,
            events=rows(qq_event("【QQ私聊 09:00 样例甲】：#3 本次启动进行中的对话", "2026-01-03T01:00:00Z", cursor=301)),
            toolcalls=rows(
                toolcall("console_send", {"text": "收到进行中的对话。"}, "[sent]", "2026-01-03T01:01:00Z", call_id="c-c1")
            ),
            transcript=rows(transcript_call("c-c1")),
        )

        # Startup of RUN_C excludes RUN_C itself; indexes RUN_A and RUN_B.
        first = sync_incremental_index(self.runs, self.corpus, self.store, exclude_run=RUN_C)
        self.assertEqual(first["run_count"], 2)
        self.assertEqual(first["chunk_count"], 2)

        # Next startup of RUN_D excludes RUN_D -> automatically includes RUN_C in the new snapshot.
        second = sync_incremental_index(self.runs, self.corpus, self.store, exclude_run=RUN_D)
        self.assertEqual(second["status"], "rebuilt")
        self.assertEqual(second["dirty_runs"], [RUN_C])
        self.assertEqual(second["chunk_count"], 3)
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("next-restart"))

    def test_legacy_adoption_preserves_files_and_refuses_smaller_scope(self):
        self.populate_initial_two_runs()
        build_corpus.build_corpus(self.runs, self.corpus)
        self.store.mkdir()
        build_index._build_legacy(self.corpus, self.store, False, self.archive)
        legacy = snapshot_store(self.corpus, self.store)
        files = sorted((self.store / "memories").glob("*.md"))
        self.assertEqual(len(files), 2)
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files}

        adopted = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(adopted["status"], "rebuilt")
        self.assertEqual(adopted["written_memories"], 2)
        self.assertEqual(adopted["unchanged_memories"], 0)
        self.assertEqual(snapshot_store(self.corpus, self.store), legacy)
        previous = (self.store / CURRENT).read_bytes()
        with self.assertRaisesRegex(ValueError, "scope"):
            sync_incremental_index(self.runs, self.corpus, self.store, folder_date_from=date(2026, 1, 2))
        self.assertEqual((self.store / CURRENT).read_bytes(), previous)
        self.assertEqual(snapshot_store(self.corpus, self.store), legacy)
        self.assertEqual({p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files}, before)

    def test_corrupt_watermark_or_missing_markdown_is_preserved_and_reported(self):
        self.populate_initial_two_runs()
        sync_incremental_index(self.runs, self.corpus, self.store)
        snap = self.active()
        pointer = self.store / CURRENT
        backup = self.work / "saved-current"
        pointer.rename(backup)
        pointer.write_bytes(b"{corrupt")
        with self.assertRaises(ValueError):
            sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(pointer.read_bytes(), b"{corrupt")
        snap.verify()
        pointer.rename(self.work / "damaged-current")
        backup.rename(pointer)
        before = pointer.read_bytes()
        missing = snap.index / "memories" / "chunk-0001.md"
        missing.rename(self.work / "detached.md")
        with self.assertRaises(ValueError):
            snap.verify()
        self.assertEqual(sync_incremental_index(self.runs, self.corpus, self.store)["status"], "up_to_date")
        self.assertFalse(missing.exists())
        self.assertEqual(pointer.read_bytes(), before)

    def test_active_os_lock_skips_and_process_crash_releases_without_unlink(self):
        self.populate_initial_two_runs()
        self.store.mkdir()
        lock_file = self.store / LOCK
        lock_file.write_bytes(b'{"pid":999999999,"started_at":1}')
        initial = lock_file.stat()
        with build_lock(self.store):
            skipped = sync_incremental_index(self.runs, self.corpus, self.store)
            self.assertEqual(skipped["status"], "skipped_locked")
            self.assertFalse((self.store / CURRENT).exists())
        child = """import os, sys
from pathlib import Path
from phase2.runtime.snapshot import build_lock
with build_lock(Path(sys.argv[1])):
    os._exit(23)
"""
        crashed = subprocess.run([sys.executable, "-B", "-c", child, str(self.store)], cwd=PROJECT, timeout=10)
        self.assertEqual(crashed.returncode, 23)
        recovered = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(recovered["status"], "rebuilt")
        self.assertEqual(recovered["chunk_count"], 2)
        self.assertTrue(os.path.samestat(initial, lock_file.stat()))
        self.assertEqual(lock_file.read_bytes(), b'{"pid":999999999,"started_at":1}')

    def test_offline_cli_keeps_source_readonly_and_rejects_unsafe_paths(self):
        self.populate_initial_two_runs()
        before = verify_source.capture_snapshot(self.runs, date(2026, 1, 1), date(2026, 1, 31))

        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        proc = subprocess.run(
            [
                sys.executable, "-B", "-c", OFFLINE_CLI,
                "--runs-root", str(self.runs),
                "--corpus", str(self.corpus),
                "--store-root", str(self.store),
                "--folder-date-from", "2026-01-01",
                "--exclude-run", RUN_D,
            ],
            cwd=PROJECT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["status"], "rebuilt")
        self.assertEqual(summary["chunk_count"], 2)
        # Metadata-only stdout must never leak raw message text.
        self.assertNotIn("aurorasync", proc.stdout)
        self.assertNotIn("琥珀渲染", proc.stdout)

        after = verify_source.capture_snapshot(self.runs, date(2026, 1, 1), date(2026, 1, 31))
        self.assertTrue(verify_source.verify_snapshots(before, after)["ok"])

        # Output inside runs_root must be rejected with exit code 2.
        bad = subprocess.run(
            [
                sys.executable, "-B", str(PROJECT / "scripts" / "phase2" / "incremental_index.py"),
                "--runs-root", str(self.runs),
                "--corpus", str(self.runs / "nested-corpus"),
                "--store-root", str(self.store),
            ],
            cwd=PROJECT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(bad.returncode, 2)

    def test_historical_run_edit_and_deletion_reconcile_identically_to_full_rebuild(self):
        self.populate_initial_two_runs()
        sync_incremental_index(self.runs, self.corpus, self.store)

        # Modify RUN_A (earlier than RUN_B) -> must re-normalize all runs.
        run_a_tools = self.runs / RUN_A / "toolcalls.jsonl"
        run_a_tools.write_bytes(
            rows(
                toolcall(
                    "qq_send",
                    {"to": "private:fixture", "text": "aurorasync timeout 调整为 95 秒。"},
                    "已发送（编号 a1）到 私聊：已向 样例甲 发送 1/1 段\nmessage_id: m101",
                    "2026-01-01T00:02:00Z",
                    call_id="c-a1",
                ),
            )
        )
        edited = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(edited["status"], "rebuilt")
        self.assertEqual(edited["dirty_runs"], [RUN_A])
        self.assertEqual(edited["reused_runs"], 0)
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("edited-a"))

        # RUN_A leaves the input. RUN_B shifts to ordinal 1 only in the new generation.
        previous = self.active()
        (self.runs / RUN_A).rename(self.work / "detached-run-a")
        removed = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(removed["status"], "rebuilt")
        self.assertEqual(removed["removed_runs"], [RUN_A])
        self.assertEqual(removed["deleted_memories"], 0)
        previous.verify()
        self.assertTrue((previous.index / "memories" / "chunk-0002.md").exists())
        self.assertFalse((self.active().index / "memories" / "chunk-0002.md").exists())
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("deleted-a"))

    def test_empty_runs_root_creates_valid_empty_store_and_fast_paths(self):
        first = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(first["status"], "rebuilt")
        self.assertEqual(first["chunk_count"], 0)
        self.assertEqual(first["message_count"], 0)
        self.assertEqual(snapshot_store(self.corpus, self.store), self.build_reference("empty"))

        second = sync_incremental_index(self.runs, self.corpus, self.store)
        self.assertEqual(second["status"], "up_to_date")
        self.assertEqual(second["chunk_count"], 0)


if __name__ == "__main__":
    unittest.main()
