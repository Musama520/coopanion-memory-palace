"""Public CLI tests for the single-user launcher. No installed application is touched."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "patches/coopanion-context-hook.patch"
CLI = REPO / "scripts/phase2/coopanion.py"


class Launcher(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="mp-launch-"))
        self.app = self.base / "app"
        self.backup = self.base / "backup"
        self.core = self.app / "resources/app/build/cortico/src/core"
        self.core.mkdir(parents=True)
        (self.app / "resources/app/package.json").write_text(
            json.dumps({"name": "coopanion", "version": "0.2.29"}))
        self.context = self.core.parent / "protocol/open-responses/context.ts"
        self.context.parent.mkdir(parents=True)
        self.context.write_text("export function message() {}\nexport function withText() {}\n"
                                "export function itemText() {}\n")
        (self.core / "markers.ts").write_text("export const EVENT_FRAME_HEADER_RE = /a/;\n"
                                               "export const eventFrameHeader = () => '';\n")
        self.loop = self.core / "loop.ts"
        self.hook = self.core / "memory_palace_hook.ts"
        # Simulate a compatible upstream upgrade with shifted context lines.
        source = PATCH.read_text(encoding="utf8").split("diff --git ")[1]
        self.clean = "// upstream shift\n" + "\n".join(
            line[1:] for line in source.splitlines()[4:] if line.startswith((" ", "-"))) + "\n"
        self.loop.write_text(self.clean, encoding="utf8")

    def apply(self, expected=0):
        result = subprocess.run([sys.executable, "-B", CLI, "--app", self.app,
                                 "--backup-dir", self.backup, "--apply"],
                                capture_output=True, text=True, encoding="utf8", timeout=20)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def test_updated_host_is_patched_once(self):
        self.assertIn("installed", self.apply())
        self.assertIn("triggerStartupIncrementalIndex", self.hook.read_text(encoding="utf8"))
        self.assertEqual(self.loop.read_text(encoding="utf8").count("await applyMemoryPalaceHook("), 1)
        self.assertIn(self.loop.name, next(self.backup.iterdir()).name)
        self.assertEqual(next(self.backup.iterdir()).read_text(encoding="utf8"), self.clean)
        stamps = [p.stat().st_mtime_ns for p in (self.loop, self.hook)]
        self.assertIn("current", self.apply())
        self.assertEqual(stamps, [p.stat().st_mtime_ns for p in (self.loop, self.hook)])
        # Updater replaced only the host loop.
        self.loop.write_text(self.clean + "// host update\n", encoding="utf8")
        self.assertIn("installed", self.apply())
        self.assertIn("// host update", self.loop.read_text(encoding="utf8"))

    def test_existing_peer_marker_is_replaced_by_event_store_lookup(self):
        self.apply()
        updated = self.loop.read_text(encoding="utf8")
        self.assertEqual(updated.count("store: this.d.store"), 1)
        previous = updated.replace("applyMemoryPalaceHook } from", "applyMemoryPalaceHook, markMemoryPeer } from")
        previous = previous.replace("log, store: this.d.store, runId:", "log, runId:")
        frame = "    if (e.tags?.length) ref.tags = e.tags;\n"
        self.loop.write_text("    markMemoryPeer(ref, e);\n" + frame + previous, encoding="utf8")
        self.assertIn("installed", self.apply())
        self.assertEqual(self.loop.read_text(encoding="utf8"), frame + updated)
        self.assertIn("current", self.apply())

    def test_missing_host_dependency_never_modifies_host(self):
        self.context.write_text("export function message() {}\n")
        self.assertIn("incompatible", self.apply(2))
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)
        self.assertFalse(self.hook.exists())

    def test_incompatible_loop_or_foreign_hook_is_untouched(self):
        self.loop.write_text("// moved API\n")
        self.assertIn("incompatible", self.apply(2))
        self.assertEqual(self.loop.read_text(), "// moved API\n")
        self.assertFalse(self.hook.exists())
        self.loop.write_text(self.clean, encoding="utf8")
        self.hook.write_text("// local edit")
        self.assertIn("incompatible", self.apply(2))
        self.assertEqual(self.hook.read_text(), "// local edit")
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)


class SingleUserHistory(unittest.TestCase):
    def test_rebuild_keeps_archive_and_filters_foreign_private_messages(self):
        from tests.phase2.test_incremental_index import RUN_A, RUN_B, qq_event, rows
        from phase2.runtime.snapshot import current_snapshot
        from phase2.adapter.normalizer import normalize_runs
        from dataclasses import asdict
        base = Path(tempfile.mkdtemp(prefix="mp-profile-"))
        root, corpus, store = (base / name for name in ("runs", "corpus", "index"))
        for rid in (RUN_A, RUN_B):
            (root / rid).mkdir(parents=True)
        (root / RUN_A / "events.jsonl").write_bytes(rows(qq_event("historical", "2026-01-01T00:01:00Z")))
        history = base / "history.jsonl"
        history.write_bytes(rows(asdict(normalize_runs(root, [RUN_A])[0])))
        profile = base / "settings.json"
        profile.write_text(json.dumps({"private_peer": "private:fixture", "history_messages": str(history)}))
        src = root / RUN_B / "events.jsonl"
        src.write_bytes(rows(qq_event("mine", "2026-01-02T01:00:00Z"),
                             qq_event("foreign", "2026-01-02T01:00:05Z", senderKey="private:other"),
                             qq_event("mixed", "2026-01-02T01:00:08Z", meta={"conv": "private:other"})))
        (root / RUN_B / "toolcalls.jsonl").write_bytes(rows({
            "ts": "2026-01-02T01:00:02Z", "tool": "qq_send", "failed": False,
            "args": {"to": "private:other", "text": "foreign reply"}, "receipt": "[delivered]"}))
        cmd = [sys.executable, "-B", REPO / "scripts/phase2/incremental_index.py",
               "--runs-root", root, "--corpus", corpus, "--store-root", store,
               "--folder-date-from", "2026-01-02", "--profile", profile]
        def run():
            return subprocess.run(cmd, capture_output=True, encoding="utf8", timeout=20)
        def messages():
            snapshot = current_snapshot(store)
            return [json.loads(s)["content_clean"] for s in
                    (snapshot.data / "messages.jsonl").read_text(encoding="utf8").splitlines()]
        self.assertEqual(run().returncode, 0)
        self.assertEqual(messages(), ["historical", "mine"])
        self.assertIn("up_to_date", run().stdout)
        with src.open("ab") as stream:
            stream.write(rows(qq_event("next", "2026-01-02T01:05:00Z")))
        self.assertIn("rebuilt", run().stdout)
        self.assertEqual(messages(), ["historical", "mine", "next"])
        profile.write_text(json.dumps({"private_peer": "private:other", "history_messages": str(history)}))
        self.assertEqual(run().returncode, 2)
        self.assertEqual(messages(), ["historical", "mine", "next"])
