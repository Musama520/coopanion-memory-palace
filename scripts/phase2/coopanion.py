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

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "patches/coopanion-context-hook.patch"
# Recognize only previous releases of our own runtime file, ignoring CRLF.
OLD_HOOKS = ("54584f7e6d47210c980deffa21c94915b2a3129e", "a297c4d", "baca949",
             "7d3b550761632f2d6b0bfcb0566a8f14d1c7a395")


def plan(app):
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
    if wanted != current:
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
        if content.count(new) == 1:
            continue
        previous = new.replace("log, store: this.d.store, runId:", "log, runId:")
        if previous != new and content.count(previous) == 1:
            content = content.replace(previous, new, 1)
            continue
        if not old.strip() or content.count(old) != 1:
            raise ValueError("host API changed")
        content = content.replace(old, new, 1)
    if content.count("await applyMemoryPalaceHook(") != 1 or content.count("from './memory_palace_hook.ts'") != 1:
        raise ValueError("ambiguous host")
    updated = content.replace("\n", "\r\n" if b"\r\n" in original else "\n").encode("utf8")
    if updated != original:
        # Remove the obsolete import before removing its export. Fresh installs write the Hook first.
        changes.insert(0 if migrating else len(changes), (loop, updated))
    return package["version"], changes


def install(path, data, backup_dir, version):
    if path.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
        backup = backup_dir / f"{path.name}.coopanion-{version}-{stamp}.bak"
        before = path.read_bytes()
        with backup.open("xb") as stream:
            stream.write(before)
        if hashlib.sha256(backup.read_bytes()).digest() != hashlib.sha256(before).digest():
            raise OSError("backup failed")
        print("backup", backup)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mp-", delete=False) as stream:
        stream.write(data)
    os.replace(stream.name, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=Path.home() / "Coopanion")
    local = next((p for p in REPO.parents if p.name.lower() == "local-project"), REPO.parent)
    parser.add_argument("--backup-dir", type=Path, default=local / "backup")
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check", "apply", "launch"):
        mode.add_argument("--" + name, action="store_true")
    args = parser.parse_args()
    app = args.app.resolve()
    try:
        version, changes = plan(app)
        if args.launch and not (app / "Coopanion.exe").is_file():
            raise ValueError("missing executable")
        if changes and not args.check:
            for path, data in changes:
                install(path, data, args.backup_dir, version)
            if plan(app)[1]:
                raise ValueError("verification failed")
        print(version, ("compatible" if args.check else "installed") if changes else "current")
        if args.launch:
            subprocess.Popen([str(app / "Coopanion.exe")], cwd=app, shell=False)
    except (ValueError, KeyError, IndexError, TypeError, StopIteration, OSError) as exc:
        print("incompatible or unavailable:", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
