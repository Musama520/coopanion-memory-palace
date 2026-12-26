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

    def check(self, expected=0):
        result = subprocess.run([sys.executable, "-B", CLI, "--app", self.app,
                                 "--backup-dir", self.backup, "--check"],
                                capture_output=True, text=True, encoding="utf8", timeout=20)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def uninstall(self, expected=0):
        result = subprocess.run([sys.executable, "-I", "-B", CLI, "--app", self.app,
                                 "--backup-dir", self.backup, "--shortcut-dir", self.base / "shortcuts", "--uninstall"],
                                capture_output=True, text=True, encoding="utf8", timeout=20)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def write_core_modules(self, *, include_loop=True, include_hook=False, raw=None):
        cm = self.app / "resources/app/build/core-modules.json"
        if raw is not None:
            cm.write_bytes(raw)
            return cm
        sources = {"build/cortico/src/core/other.ts": "export const other = 1;\n"}
        if include_loop:
            sources["build/cortico/src/core/loop.ts"] = "export class MainLoop {}\n"
        if include_hook:
            sources["build/cortico/src/core/memory_palace_hook.ts"] = "export function applyMemoryPalaceHook() {}\n"
        payload = {"packages": {"fixture-pkg": {"version": "1.0.0"}}, "sources": sources}
        # Deliberately keep non-canonical formatting to prove byte-for-byte backup restoration.
        data = json.dumps(payload, indent=2).encode("utf8")
        cm.write_bytes(data)
        return cm

    def test_broken_loader_is_not_current(self):
        self.apply()
        resources = self.app / "resources/app"
        (resources / "core").mkdir()
        (resources / "core/modules.mjs").write_text("throw new Error('broken loader');\n")
        self.write_core_modules(include_loop=False)
        before = self.loop.read_bytes(), self.hook.read_bytes()
        result = self.check(2)
        self.assertIn("runtime", result)
        self.assertEqual((self.loop.read_bytes(), self.hook.read_bytes()), before)

    def test_failed_live_probe_never_launches_executable(self):
        from unittest.mock import patch
        from scripts.phase2 import coopanion
        self.apply()
        (self.app / "Coopanion.exe").touch()
        args = ["coopanion.py", "--launch", "--app", str(self.app), "--backup-dir", str(self.backup)]
        with patch.object(sys, "argv", args), patch.object(coopanion, "runtime_command", return_value=["node"]), \
                patch.object(coopanion, "probe_runtime", side_effect=ValueError("probe failed")) as probe, \
                patch.object(subprocess, "Popen") as start:
            self.assertEqual(coopanion.main(), 2)
            probe.assert_called_once()
            start.assert_not_called()

    def test_restore_refuses_ambiguous_backups_or_different_metadata(self):
        from scripts.phase2.coopanion import _find_core_modules_backup, CORE_LOOP_KEY
        self.backup.mkdir()
        current = {"sources": {"other": "ok"}, "extra": 1}
        for i, extra in enumerate([2, 1, 1]):
            candidate = self.backup / f"core-modules.json.coopanion-0.2.29-{i}.bak"
            obj = {"sources": {"other": "ok", CORE_LOOP_KEY: str(i)}, "extra": extra}
            candidate.write_bytes(json.dumps(obj).encode())
            result = _find_core_modules_backup(self.backup, "0.2.29", current)
            if i == 1:
                self.assertEqual(result, candidate.read_bytes())
            else:
                self.assertIsNone(result)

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

    @staticmethod
    def as_v025(source):
        return source.replace("MEMORY_SEARCH_SCHEMA, type MemorySearch, ", "").replace(
            "    const memorySearch: MemorySearch = {};\n", "").replace("        memorySearch,\n", "").replace(
            "      const perRound = memorySearch.tool ? [...schemas, MEMORY_SEARCH_SCHEMA] : schemas;\n", ""
        ).replace("prepareMemoryPalaceTools(perRound,", "prepareMemoryPalaceTools(schemas,").replace(
            "\n          ?? (memorySearch.tool?.name === call.name ? memorySearch.tool : undefined);", ";")

    def test_v025_hook_upgrade_and_uninstall(self):
        from scripts.phase2.coopanion import OLD_HOOKS, inspect_host
        self.assertIn("137cf6018cfc2571d1152fac3038e3fcfa327e01", OLD_HOOKS)
        self.apply()
        current = self.loop.read_text(encoding="utf8")
        before = self.as_v025(current)
        self.assertNotIn("memorySearch", before)
        self.loop.write_text(before, encoding="utf8")
        self.assertFalse(inspect_host(self.app)["effective"])
        self.assertIn("installed", self.apply())
        self.assertEqual(self.loop.read_text(encoding="utf8"), current)
        self.assertIn("current", self.apply())
        self.loop.write_text(before, encoding="utf8")
        self.uninstall()
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

    @classmethod
    def as_v024(cls, source):
        return cls.as_v025(source).replace("observeMemoryPalaceResponse, ", "").replace(
            "        request: { round: roundNo, schemas, hardTokens: () => this.d.context.hardTokens() },\n", ""
        ).replace("      observeMemoryPalaceResponse(mpAudit, { round: roundNo, calls, meters, incomplete: !!incomplete, log });\n", "")

    def test_v024_hook_upgrade_and_old_callsite_uninstall(self):
        from scripts.phase2.coopanion import OLD_HOOKS, inspect_host
        self.assertIn("eee044ca12d5b5710baee25645074a6634c733a9", OLD_HOOKS)
        self.apply()
        current = self.loop.read_text(encoding="utf8")
        before = self.as_v024(current)
        self.assertNotIn("observeMemoryPalaceResponse", before)
        self.loop.write_text(before, encoding="utf8")
        self.assertFalse(inspect_host(self.app)["effective"])
        self.assertIn("compatible", self.check())
        self.assertIn("installed", self.apply())
        self.assertEqual(self.loop.read_text(encoding="utf8"), current)
        self.assertIn("current", self.apply())
        self.loop.write_text(before, encoding="utf8")
        self.uninstall()
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

    def test_v023_callsite_upgrades_without_repeating_the_guard(self):
        self.apply()
        current = self.loop.read_text(encoding="utf8")
        v024 = self.as_v024(current)
        self.assertIn('prepareMemoryPalaceTools(schemas, mpAudit)', v024)
        v023 = v024.replace("prepareMemoryPalaceTools, ", "").replace(
            "      const requestSchemas = prepareMemoryPalaceTools(schemas, mpAudit);\n", "").replace(
            "schemas: requestSchemas,", "schemas,").replace(
            "responseRequest(spec, requestOutbound, requestSchemas)", "responseRequest(spec, requestOutbound, schemas)")
        self.assertNotEqual(v023, v024)
        self.loop.write_text(v023, encoding="utf8")
        self.assertIn("compatible", self.check())
        self.assertIn("installed", self.apply())
        self.assertEqual(self.loop.read_text(encoding="utf8"), current)
        self.assertIn("files-current", self.check())
        self.uninstall()
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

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

    def test_core_modules_shadowed_check_warns_even_when_disk_patched(self):
        from scripts.phase2.coopanion import inspect_host
        self.apply()
        self.write_core_modules(include_loop=True)
        out = self.check()
        self.assertIn("compatible", out)
        self.assertNotIn("current", out)
        self.assertIn("warning:", out)
        self.assertIn("build/core-modules.json", out)
        info = inspect_host(self.app)
        self.assertEqual(info["loop_patched"], True)
        self.assertEqual(info["hook_present"], True)
        self.assertEqual(info["core_modules_present"], True)
        self.assertEqual(info["core_modules_shadows_loop"], True)
        self.assertEqual(info["effective"], False)

    def test_core_modules_apply_backs_up_evicts_loop_and_is_idempotent(self):
        from scripts.phase2.coopanion import inspect_host
        cm = self.write_core_modules(include_loop=True)
        original_cm = cm.read_bytes()
        self.assertIn("installed", self.apply())
        cm_backups = list(self.backup.glob("core-modules.json.coopanion-0.2.29-*.bak"))
        self.assertEqual(len(cm_backups), 1)
        self.assertEqual(cm_backups[0].read_bytes(), original_cm)

        updated = json.loads(cm.read_text(encoding="utf8"))
        self.assertNotIn("build/cortico/src/core/loop.ts", updated["sources"])
        self.assertNotIn("build/cortico/src/core/memory_palace_hook.ts", updated["sources"])
        self.assertEqual(updated["sources"]["build/cortico/src/core/other.ts"], "export const other = 1;\n")
        self.assertEqual(updated["packages"], {"fixture-pkg": {"version": "1.0.0"}})

        stamps = [p.stat().st_mtime_ns for p in (self.loop, self.hook, cm)]
        check_out = self.check()
        self.assertIn("current", check_out)
        self.assertNotIn("warning:", check_out)
        self.assertIn("current", self.apply())
        self.assertEqual(stamps, [p.stat().st_mtime_ns for p in (self.loop, self.hook, cm)])
        info = inspect_host(self.app)
        self.assertEqual(info["effective"], True)
        self.assertEqual(info["core_modules_present"], True)
        self.assertEqual(info["core_modules_shadows_loop"], False)

    def test_core_modules_uninstall_restores_exact_bytes_and_is_idempotent(self):
        cm = self.write_core_modules(include_loop=True)
        original_cm = cm.read_bytes()
        self.assertIn("installed", self.apply())
        self.assertNotEqual(cm.read_bytes(), original_cm)

        self.assertIn("uninstalled", self.uninstall())
        self.assertEqual(cm.read_bytes(), original_cm)
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

        self.assertIn("uninstalled", self.uninstall())
        self.assertEqual(cm.read_bytes(), original_cm)
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

    def test_core_modules_uninstall_without_backup_restores_loop_and_warns(self):
        cm = self.write_core_modules(include_loop=True)
        self.assertIn("installed", self.apply())
        self.backup = self.base / "empty-backup"
        out = self.uninstall()
        self.assertIn("uninstalled", out)
        self.assertIn("warning:", out)
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)
        self.assertNotIn("build/cortico/src/core/loop.ts", json.loads(cm.read_text(encoding="utf8"))["sources"])

    def test_upgrade_from_v020_alpha2_and_uninstall_reverts_cleanly(self):
        import hashlib
        from scripts.phase2.coopanion import OLD_HOOKS

        # Always verify upgrading and uninstalling the v0.2.0-alpha.2 loop.ts call-site shape
        # (without requestHandoff), independent of current Git HEAD.
        self.assertIn("installed", self.apply())
        current_loop = self.loop.read_text(encoding="utf8")
        v020_loop = current_loop.replace(
            "        requestHandoff: () => this.requestContextHandoff(),\n", "", 1
        )
        self.assertNotEqual(v020_loop, current_loop)
        self.loop.write_text(v020_loop, encoding="utf8")

        self.assertIn("installed", self.apply())
        upgraded_loop = self.loop.read_text(encoding="utf8")
        self.assertIn("requestHandoff: () => this.requestContextHandoff()", upgraded_loop)
        self.assertIn("maybeGuardSessionAccumulation", self.hook.read_text(encoding="utf8"))
        self.assertIn("current", self.check())
        self.assertIn("uninstalled", self.uninstall())
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

        # Uninstalling directly from the older v0.2.0-alpha.2 loop shape also reverts cleanly.
        self.loop.write_text(v020_loop, encoding="utf8")
        self.assertIn("uninstalled", self.uninstall())
        self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

        # Conditional sub-check against immutable commit beb146e for real OLD_HOOKS blob upgrade.
        proc = subprocess.run(
            ["git", "-C", str(REPO), "show", "beb146e:patches/coopanion-context-hook.patch"],
            capture_output=True, text=True, encoding="utf8", timeout=20,
        )
        if proc.returncode == 0:
            sec = next(s for s in proc.stdout.replace("\r\n", "\n").split("diff --git ")
                       if s.startswith("a/src/core/memory_palace_hook.ts "))
            lines = sec.splitlines()
            header = next(i for i, line in enumerate(lines) if line.startswith("@@ "))
            old_hook_bytes = "".join(line[1:] + "\n" for line in lines[header + 1:]).encode("utf8")
            oid = hashlib.sha1(b"blob %d\0" % len(old_hook_bytes) + old_hook_bytes).hexdigest()
            self.assertTrue(oid.startswith(OLD_HOOKS), oid)

            self.loop.write_text(v020_loop, encoding="utf8")
            self.hook.write_bytes(old_hook_bytes)
            self.assertIn("installed", self.apply())
            self.assertIn("requestHandoff: () => this.requestContextHandoff()",
                          self.loop.read_text(encoding="utf8"))
            self.assertIn("maybeGuardSessionAccumulation", self.hook.read_text(encoding="utf8"))
            self.assertIn("uninstalled", self.uninstall())
            self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)

    def test_malformed_core_modules_fails_cleanly_without_modifying_host(self):
        for payload in (b"{broken json", json.dumps({"sources": []}).encode("utf8")):
            cm = self.write_core_modules(raw=payload)
            self.assertIn("incompatible", self.check(2))
            self.assertIn("incompatible", self.apply(2))
            self.assertEqual(cm.read_bytes(), payload)
            self.assertEqual(self.loop.read_text(encoding="utf8"), self.clean)
            self.assertFalse(self.hook.exists())

    def test_inspect_host_states(self):
        from scripts.phase2.coopanion import inspect_host
        info = inspect_host(self.app)
        self.assertEqual(info, {
            "version": "0.2.29",
            "loop_patched": False,
            "hook_present": False,
            "core_modules_present": False,
            "core_modules_shadows_loop": False,
            "effective": False,
        })

        self.write_core_modules(include_loop=True)
        info = inspect_host(self.app)
        self.assertEqual(info["core_modules_present"], True)
        self.assertEqual(info["core_modules_shadows_loop"], True)
        self.assertEqual(info["effective"], False)

        self.assertIn("installed", self.apply())
        info = inspect_host(self.app)
        self.assertEqual(info["loop_patched"], True)
        self.assertEqual(info["hook_present"], True)
        self.assertEqual(info["core_modules_present"], True)
        self.assertEqual(info["core_modules_shadows_loop"], False)
        self.assertEqual(info["effective"], True)

        self.write_core_modules(include_loop=False, include_hook=True)
        info = inspect_host(self.app)
        self.assertEqual(info["core_modules_shadows_loop"], True)
        self.assertEqual(info["effective"], False)

        self.write_core_modules(include_loop=False, include_hook=False)
        from unittest.mock import patch
        original = Path.is_file
        with patch.object(Path, "is_file", lambda path: False if path == self.hook else original(path)):
            info = inspect_host(self.app)
        self.assertEqual(info["loop_patched"], True)
        self.assertEqual(info["hook_present"], False)
        self.assertEqual(info["core_modules_shadows_loop"], False)
        self.assertEqual(info["effective"], False)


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
