"""Check/install the local Hook before launch. No downloads, service or scheduled task."""
import argparse
from datetime import datetime
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import sys

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "patches/coopanion-context-hook.patch"
CORE_MODULES_REL = Path("build/core-modules.json")
CORE_LOOP_KEY = "build/cortico/src/core/loop.ts"
CORE_HOOK_KEY = "build/cortico/src/core/memory_palace_hook.ts"
# Recognize only previous releases of our own runtime file, ignoring CRLF.
OLD_HOOKS = (
    "54584f7e6d47210c980deffa21c94915b2a3129e",
    "a297c4d",
    "baca949",
    "7d3b550761632f2d6b0bfcb0566a8f14d1c7a395",
    "b584149b65a45f82259473d55a367a0bcb50d815",
    "c1f4a1eeeafac57e11d003fe3703629bb023203b",
)


def _load_core_modules(path):
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid core-modules.json") from exc
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        raise ValueError("unexpected core-modules.json format")
    return data


def _find_core_modules_backup(backup_dir, version, current_data):
    if not backup_dir or not backup_dir.is_dir():
        return None
    pattern = f"{CORE_MODULES_REL.name}.coopanion-{version}-*.bak"
    candidates = sorted(backup_dir.glob(pattern), key=lambda p: p.name, reverse=True)
    for candidate in candidates:
        try:
            raw = candidate.read_bytes()
            bak_data = json.loads(raw.decode("utf8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(bak_data, dict) or not isinstance(bak_data.get("sources"), dict):
            continue
        if CORE_LOOP_KEY not in bak_data["sources"]:
            continue
        if bak_data.get("packages") != current_data.get("packages"):
            continue
        stripped = {k: v for k, v in bak_data["sources"].items() if k not in (CORE_LOOP_KEY, CORE_HOOK_KEY)}
        if stripped == current_data["sources"]:
            return raw
    return None


def inspect_host(app):
    """Read-only diagnostic summary of disk patch and core-modules.json loading state."""
    resources = Path(app) / "resources/app"
    package = json.loads((resources / "package.json").read_bytes())
    if package.get("name") != "coopanion":
        raise ValueError("unexpected application")
    core = resources / "build/cortico/src/core"
    loop = core / "loop.ts"
    hook = core / "memory_palace_hook.ts"
    core_modules = resources / CORE_MODULES_REL
    loop_text = loop.read_text(encoding="utf8") if loop.is_file() else ""
    loop_patched = (
        loop_text.count("await applyMemoryPalaceHook(") == 1
        and loop_text.count("from './memory_palace_hook.ts'") == 1
    )
    hook_present = hook.is_file()
    core_modules_present = core_modules.is_file()
    core_modules_shadows_loop = False
    if core_modules_present:
        cm_data = _load_core_modules(core_modules)
        core_modules_shadows_loop = (
            CORE_LOOP_KEY in cm_data["sources"] or CORE_HOOK_KEY in cm_data["sources"]
        )
    return {
        "version": package["version"],
        "loop_patched": loop_patched,
        "hook_present": hook_present,
        "core_modules_present": core_modules_present,
        "core_modules_shadows_loop": core_modules_shadows_loop,
        "effective": bool(loop_patched and hook_present and not core_modules_shadows_loop),
    }


def _loop_previous_variants(new):
    """Known earlier call-site shapes so in-place upgrades and uninstalls stay lossless."""
    variants = []
    without_handoff = new.replace(
        "        log, store: this.d.store, runId: (this.d.transcript as unknown as { run?: string } | undefined)?.run,\n"
        "        requestHandoff: () => this.requestContextHandoff(),\n",
        "        log, store: this.d.store, runId: (this.d.transcript as unknown as { run?: string } | undefined)?.run,\n",
    )
    for cand in (
        without_handoff,
        without_handoff.replace("log, store: this.d.store, runId:", "log, runId:"),
        new.replace("log, store: this.d.store, runId:", "log, runId:"),
    ):
        if cand != new and cand not in variants:
            variants.append(cand)
    return variants


def plan(app, uninstall=False, backup_dir=None):
    resources = app / "resources/app"
    package = json.loads((resources / "package.json").read_bytes())
    if package["name"] != "coopanion":
        raise ValueError("unexpected application")
    core = resources / "build/cortico/src/core"
    for module, exports in (
        (core / "markers.ts", ("EVENT_FRAME_HEADER_RE", "eventFrameHeader")),
        (core.parent / "protocol/open-responses/context.ts", ("message", "itemText", "withText")),
    ):
        definitions = module.read_text(encoding="utf8")
        if any(not re.search(rf"(?m)^export (?:const|function) {name}\b", definitions) for name in exports):
            raise ValueError("host exports changed")
    loop = core / "loop.ts"
    hook = core / "memory_palace_hook.ts"
    changes = []
    sections = PATCH.read_text(encoding="utf8").split("diff --git ")
    source = next(s for s in sections if s.startswith("a/src/core/memory_palace_hook.ts "))
    lines = source.splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("@@ "))
    body = lines[header + 1:]
    if not body or any(not line.startswith("+") for line in body):
        raise ValueError("invalid Hook patch")
    wanted = "".join(line[1:] + "\n" for line in body).encode("utf8")
    current = hook.read_bytes().replace(b"\r\n", b"\n") if hook.exists() else b""
    if not uninstall and wanted != current:
        oid = hashlib.sha1(b"blob %d\0" % len(current) + current).hexdigest()
        if hook.exists() and not oid.startswith(OLD_HOOKS):
            raise ValueError("unknown local Hook")
        changes.append((hook, wanted))

    # Match complete context blocks, never line numbers. Preserve unrelated host changes.
    original = loop.read_bytes()
    content = original.decode("utf8").replace("\r\n", "\n")
    # Migrate the earlier object-identity Hook without rewriting unrelated host code.
    marker = "    markMemoryPeer(ref, e);\n"
    migrating = marker in content
    if migrating:
        content = content.replace("import { applyMemoryPalaceHook, markMemoryPeer } from './memory_palace_hook.ts';",
                                  "import { applyMemoryPalaceHook } from './memory_palace_hook.ts';", 1)
        tags = "    if (e.tags?.length) ref.tags = e.tags;"
        content = content.replace(marker + tags, tags, 1)
    if "markMemoryPeer" in content:
        raise ValueError("unexpected peer marker")
    for block in re.split(r"(?m)^@@ .*?\n", sections[1])[1:]:
        old = "".join(line[1:] for line in block.splitlines(True) if line.startswith((" ", "-")))
        new = "".join(line[1:] for line in block.splitlines(True) if line.startswith((" ", "+")))
        previous_variants = _loop_previous_variants(new)
        if uninstall:
            if content.count(old) == 1:
                continue
            matched = next((cand for cand in (new, *previous_variants) if cand.strip() and content.count(cand) == 1), None)
            if matched is None:
                raise ValueError("host API changed")
            content = content.replace(matched, old, 1)
            continue
        if content.count(new) == 1:
            continue
        matched_prev = next((cand for cand in previous_variants if content.count(cand) == 1), None)
        if matched_prev is not None:
            content = content.replace(matched_prev, new, 1)
            continue
        if not old.strip() or content.count(old) != 1:
            raise ValueError("host API changed")
        content = content.replace(old, new, 1)
    expected = 0 if uninstall else 1
    if (content.count("await applyMemoryPalaceHook(") != expected
            or content.count("from './memory_palace_hook.ts'") != expected):
        raise ValueError("ambiguous host")
    updated = content.replace("\n", "\r\n" if b"\r\n" in original else "\n").encode("utf8")
    if updated != original:
        # Remove the obsolete import before removing its export. Fresh installs write the Hook first.
        changes.insert(0 if migrating else len(changes), (loop, updated))

    # Option A for Coopanion 0.2.30+: evict loop.ts from build/core-modules.json so modules.mjs
    # falls back to tsx for the patched disk loop.ts + memory_palace_hook.ts while keeping all other
    # precompiled modules cached in memory. Restore original bytes from backup on --uninstall.
    core_modules = resources / CORE_MODULES_REL
    if core_modules.is_file():
        cm_data = _load_core_modules(core_modules)
        shadowed = CORE_LOOP_KEY in cm_data["sources"] or CORE_HOOK_KEY in cm_data["sources"]
        if not uninstall:
            if shadowed:
                updated_sources = {
                    k: v for k, v in cm_data["sources"].items()
                    if k not in (CORE_LOOP_KEY, CORE_HOOK_KEY)
                }
                updated_cm = {**cm_data, "sources": updated_sources}
                updated_cm_bytes = json.dumps(
                    updated_cm, ensure_ascii=False, separators=(",", ":")
                ).encode("utf8")
                changes.append((core_modules, updated_cm_bytes))
        elif CORE_LOOP_KEY not in cm_data["sources"]:
            restored = _find_core_modules_backup(backup_dir, package["version"], cm_data)
            if restored is not None:
                changes.append((core_modules, restored))

    return package["version"], changes


def backup_file(path, backup_dir, version):
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
    backup = backup_dir / f"{path.name}.coopanion-{version}-{stamp}.bak"
    before = path.read_bytes()
    with backup.open("xb") as stream:
        stream.write(before)
    if hashlib.sha256(backup.read_bytes()).digest() != hashlib.sha256(before).digest():
        raise OSError("backup failed")
    print("backup", backup)


def install(path, data, backup_dir, version):
    if path.exists():
        backup_file(path, backup_dir, version)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mp-", delete=False) as stream:
        stream.write(data)
    os.replace(stream.name, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=Path.home() / "Coopanion")
    local = next((p for p in REPO.parents if p.name.lower() == "local-project"), REPO.parent)
    parser.add_argument("--backup-dir", type=Path, default=local / "backup")
    parser.add_argument("--shortcut-dir", type=Path, action="append", default=[],
                        help="Only check this folder for Coopanion.lnk, repeat for multiple folders")
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check", "apply", "launch", "restore-shortcuts", "uninstall"):
        mode.add_argument("--" + name, action="store_true")
    args = parser.parse_args()
    app = args.app.resolve()

    def shortcuts(restore):
        if sys.platform == "win32":
            from win_shortcuts import update_shortcuts
            update_shortcuts(app, Path(__file__).resolve(), [p.absolute() for p in args.shortcut_dir],
                             args.backup_dir.resolve(), backup_file, restore)

    try:
        # Restore the user's entry points even if a newer host is no longer patchable.
        if args.uninstall or args.restore_shortcuts:
            shortcuts(restore=True)
            if args.restore_shortcuts:
                return 0
        version, changes = plan(app, args.uninstall, backup_dir=args.backup_dir)
        if args.launch and not (app / "Coopanion.exe").is_file():
            raise ValueError("missing executable")
        if changes and not args.check:
            for path, data in changes:
                install(path, data, args.backup_dir, version)
            if plan(app, args.uninstall, backup_dir=args.backup_dir)[1]:
                raise ValueError("verification failed")
        status = "current"
        if changes:
            status = "compatible" if args.check else "installed"
        print(version, "uninstalled" if args.uninstall else status)
        if args.check:
            info = inspect_host(app)
            if info["core_modules_shadows_loop"]:
                print("warning: build/core-modules.json shadows loop.ts; run --apply to evict cached loop.ts")
        if args.uninstall:
            cm_path = app / "resources/app" / CORE_MODULES_REL
            if cm_path.is_file() and CORE_LOOP_KEY not in _load_core_modules(cm_path)["sources"]:
                print("warning: no matching core-modules.json backup found; disk loop.ts restored and will load via tsx")
        if args.apply and (app / "Coopanion.exe").is_file():
            shortcuts(restore=False)
        if args.launch:
            subprocess.Popen([str(app / "Coopanion.exe")], cwd=app, shell=False)
    except (ValueError, KeyError, IndexError, TypeError, StopIteration, OSError, subprocess.SubprocessError) as exc:
        if args.launch and sys.platform == "win32" and sys.stderr is None:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, f"未能启动 Coopanion。请用 Start-Coopanion.cmd 查看详情。\n"
                   f"可用 --restore-shortcuts 恢复原入口。\n{exc}",
                "Coopanion Memory Palace", 0x30)
        print("incompatible or unavailable:", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
