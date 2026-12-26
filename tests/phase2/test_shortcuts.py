"""Real Windows .lnk files in an isolated directory. Never inspect the user's desktop."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from tests.phase2 import test_single_user


@unittest.skipUnless(sys.platform == "win32", "requires Windows Shell shortcuts")
class Shortcuts(unittest.TestCase):
    def setUp(self):
        self.host = test_single_user.Launcher()
        self.host.setUp()
        self.exe = self.host.app / "Coopanion.exe"
        self.exe.touch()
        self.desktop = self.host.base / "模拟 Desktop & test"
        self.programs = self.host.base / "Start Menu"
        self.directories = [self.desktop, self.programs]
        for directory in self.directories:
            directory.mkdir()
        self.links = [directory / "Coopanion.lnk" for directory in self.directories]
        for i, link in enumerate(self.links):
            self.shortcut(link, self.exe, icon=f"{self.exe},3" if i == 0 else "")
        self.original = [p.read_bytes() for p in self.links]

    def shortcut(self, path, target=None, args="", icon=""):
        script = """
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:TEST_LINK)
if($env:TEST_TARGET){
    $s.TargetPath=$env:TEST_TARGET
    $s.Arguments=$env:TEST_ARGS
    $s.WorkingDirectory=Split-Path -Parent $env:TEST_TARGET
    $s.Description='fixture'
    if($env:TEST_ICON){$s.IconLocation=$env:TEST_ICON}
    $s.Save()
}
@($s.TargetPath,$s.Arguments,$s.IconLocation,$s.Description,$s.WorkingDirectory) | ConvertTo-Json -Compress
"""
        env = dict(os.environ, TEST_LINK=str(path), TEST_TARGET=str(target or ""),
                   TEST_ARGS=args, TEST_ICON=icon)
        return json.loads(subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, timeout=20, encoding="utf-8-sig"))

    def cli(self, action, expected=0):
        # The .lnk fixtures target an empty EXE. Stub only the Node probe in this
        # subprocess. The actual loader chain is exercised by loader-probe.mjs.
        entry = (
            "import sys; "
            "sys.path.insert(0, sys.argv.pop(1)); import coopanion; "
            "coopanion.runtime_command = lambda app: ['fixture']; "
            "coopanion.probe_runtime = lambda app, command: None; "
            "raise SystemExit(coopanion.main())"
        )
        args = [sys.executable, "-B", "-c", entry, test_single_user.CLI.parent,
                "--app", self.host.app, "--backup-dir", self.host.backup, action]
        for folder in self.directories:
            args.extend(["--shortcut-dir", folder])
        reply = subprocess.run(args, capture_output=True, text=True, timeout=30)
        self.assertEqual(reply.returncode, expected, reply.stderr + reply.stdout)
        return reply.stdout

    def test_apply_routes_both_existing_shortcuts_and_preserves_icon(self):
        self.cli("--apply")
        for i, link in enumerate(self.links):
            target, args, icon, description, cwd = self.shortcut(link)
            self.assertIn(Path(target).name.lower(), ("pythonw.exe", "python.exe"))
            self.assertIn(str(test_single_user.CLI), args)
            self.assertIn("--launch", args)
            self.assertIn(str(self.host.app), args)
            self.assertEqual(icon, f"{self.exe},{3 if i == 0 else 0}")
            self.assertEqual(description, "fixture")
            self.assertEqual(Path(cwd), self.host.app)
        stamps = [p.stat().st_mtime_ns for p in self.links]
        self.cli("--apply")
        self.assertEqual(stamps, [p.stat().st_mtime_ns for p in self.links])

    def test_uninstall_restores_original_bytes_and_preserves_upstream_edits(self):
        self.cli("--apply")
        with self.host.loop.open("a", encoding="utf8") as f:
            f.write("// upstream edit\n")
        self.cli("--uninstall")
        self.assertEqual([p.read_bytes() for p in self.links], self.original)
        self.assertEqual(self.host.loop.read_text(encoding="utf8"), self.host.clean + "// upstream edit\n")
        self.cli("--uninstall")
        self.assertEqual([p.read_bytes() for p in self.links], self.original)

    def test_restore_after_incompatible_update_skips_user_changed_link(self):
        self.cli("--apply")
        self.host.loop.write_text("// new host API\n")
        self.shortcut(self.links[0], self.exe, "--custom")
        custom = self.links[0].read_bytes()
        self.cli("--restore-shortcuts")
        self.assertEqual(self.links[1].read_bytes(), self.original[1])
        self.assertEqual(self.links[0].read_bytes(), custom)
        self.assertEqual(self.host.loop.read_text(), "// new host API\n")

    def test_custom_shortcuts_and_missing_folders_are_left_alone(self):
        self.shortcut(self.links[0], self.exe, "--custom")
        self.shortcut(self.links[1], Path(sys.executable))
        missing = self.host.base / "missing"
        self.directories.append(missing)
        before = [p.read_bytes() for p in self.links]
        self.cli("--apply")
        self.assertEqual([p.read_bytes() for p in self.links], before)
        self.assertFalse(missing.exists())

    def test_apply_and_uninstall_with_core_modules_restores_links_and_bytes(self):
        cm = self.host.write_core_modules(include_loop=True)
        original_cm = cm.read_bytes()
        self.cli("--apply")
        for link in self.links:
            _, args, _, _, _ = self.shortcut(link)
            self.assertIn("--launch", args)
        after_apply = json.loads(cm.read_text(encoding="utf8"))
        self.assertNotIn("build/cortico/src/core/loop.ts", after_apply["sources"])
        self.assertIn("build/cortico/src/core/other.ts", after_apply["sources"])
        self.assertEqual(after_apply["packages"], {"fixture-pkg": {"version": "1.0.0"}})

        self.cli("--uninstall")
        self.assertEqual([p.read_bytes() for p in self.links], self.original)
        self.assertEqual(cm.read_bytes(), original_cm)
        self.assertEqual(self.host.loop.read_text(encoding="utf8"), self.host.clean)
