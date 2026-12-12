"""Route existing, ordinary per-user Coopanion shortcuts through the checked launcher."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


# Pass paths as data, including spaces, apostrophes and non-ASCII characters.
_SHELL = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$spec = $env:MP_LINK_JOB | ConvertFrom-Json
$dirs = $spec.dirs
if (!$dirs) {
    $start = [Environment]::GetFolderPath('Programs')
    $dirs = @([Environment]::GetFolderPath('DesktopDirectory'), $start)
    if ($start) { $dirs += (Join-Path $start 'Coopanion') }
}
$shell = New-Object -ComObject WScript.Shell
$result = foreach ($dir in $dirs) {
    if (!$dir -or !(Test-Path -LiteralPath $dir -PathType Container)) { continue }
    if ((Get-Item -LiteralPath $dir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
    $name = if ($spec.write) { $spec.file } else { 'Coopanion.lnk' }
    $path = Join-Path $dir $name
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { continue }
    if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
    $link = $shell.CreateShortcut($path)
    if ($spec.write) {
        $cwd = $link.WorkingDirectory
        $link.TargetPath = $spec.target
        $link.WorkingDirectory = $cwd
        $link.Arguments = $spec.args
        $link.IconLocation = $spec.icon
        $link.Save()
        $link = $shell.CreateShortcut($path)
    }
    [PSCustomObject]@{path=$path; target=$link.TargetPath; args=$link.Arguments; icon=$link.IconLocation
                      cwd=$link.WorkingDirectory; description=$link.Description; hotkey=$link.Hotkey; style=$link.WindowStyle}
}
ConvertTo-Json -InputObject @($result) -Compress
"""


def _shell(dirs, **job):
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    spec = json.dumps(dict(dirs=[str(p) for p in dirs], **job))
    output = subprocess.check_output(
        [exe, "-NoProfile", "-NonInteractive", "-Command", _SHELL],
        env=dict(os.environ, MP_LINK_JOB=spec), timeout=20, encoding="utf-8-sig",
        creationflags=subprocess.CREATE_NO_WINDOW)
    return json.loads(output)


def update_shortcuts(app, launcher, directories, backup_dir, backup, restore):
    host = app / "Coopanion.exe"
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    target = windowless if windowless.is_file() else python
    args = subprocess.list2cmdline(["-B", str(launcher), "--launch", "--app", str(app),
                                    "--backup-dir", str(backup_dir)])
    links = _shell(directories)
    if not links:
        print("shortcuts: none found, use Start-Coopanion.cmd")
    for link in links:
        path = Path(link["path"])
        ours = Path(link["target"]) == target and link["args"] == args
        original = Path(link["target"]) == host and not link["args"]
        if (ours and not restore) or (original and restore):
            print("shortcut current", path)
            continue
        if not (ours if restore else original):
            print("shortcut skipped (custom target or arguments)", path)
            continue
        icon = link["icon"] if link["icon"] not in ("", ",0") else f"{host},0"
        # Distinguish same-named links and leave later user edits alone.
        identity = [str(path).lower(), icon, link["cwd"], link["description"], link["hotkey"], link["style"]]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:12]
        data = path.read_bytes()
        if restore:
            saved = sorted(backup_dir.glob(f"{path.name}.coopanion-shortcut-{key}-*.bak"))
            if not saved:
                raise ValueError(f"shortcut changed or missing original backup: {path}")
            data = saved[-1].read_bytes()
        backup(path, backup_dir, ("restore-" if restore else "shortcut-") + key)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".lnk", delete=False) as stream:
            stream.write(data)
        staged = Path(stream.name)
        if restore:
            os.replace(staged, path)
            print("shortcut restored", path)
            continue
        saved, = _shell([path.parent], write=True, file=staged.name,
                        target=str(target), args=args, icon=icon)
        if (Path(saved["target"]) != target or saved["args"] != args or saved["icon"] != icon):
            raise ValueError(f"shortcut verification failed: {staged}")
        os.replace(staged, path)
        print("shortcut connected", path)
