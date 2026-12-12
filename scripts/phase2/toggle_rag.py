"""Manage the local, default-off Cortico Memory Palace request hook."""

import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def _defaults(local_app_data: Path) -> dict:
    return {
        "enabled": False,
        "max_injection_chars": 1500,
        "recent_window_turns": 10,
        "prune_chunk_size": 6,
        "always_prune": True,
        "relevance_threshold": 6.0,
        "top_k": 3,
        "timeout_ms": 1500,
        "python_exe": "python",
        "repo_root": str(Path(__file__).resolve().parents[2]),
        "store_root": str(local_app_data / "Memory-Palace-Lite" / "phase2" / "index"),
    }


def _read(path: Path, defaults: dict) -> dict:
    try:
        with path.open(encoding="utf-8-sig") as stream:
            settings = json.load(stream)
    except FileNotFoundError:
        return defaults
    if not isinstance(settings, dict):
        raise ValueError("hook settings must be a JSON object")
    return {**defaults, **settings}


def _write(path: Path, settings: dict) -> None:
    data = json.dumps(settings, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                            prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--on", action="store_true")
    mode.add_argument("--off", action="store_true")
    mode.add_argument("--status", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--max-chars", type=int)
    args = parser.parse_args(argv)
    if args.max_chars is not None and args.max_chars < 120:
        parser.error("--max-chars must be at least 120")
    if args.status and args.max_chars is not None:
        parser.error("--status cannot change settings")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data and args.config is None:
        parser.error("LOCALAPPDATA is unset, use --config")
    local_root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    config = args.config or local_root / "Memory-Palace-Lite" / "phase2" / "config" / "hook-settings.json"
    defaults = _defaults(local_root)

    try:
        if args.off:
            try:
                settings = _read(config, defaults)
            except ValueError:
                # Invalid settings already keep the hook off. Preserve the file for repair.
                print(json.dumps({"enabled": False, "reason": "invalid_settings"}))
                return 0
        else:
            settings = _read(config, defaults)
        if args.on or args.off:
            settings["enabled"] = args.on
        if args.max_chars is not None:
            settings["max_injection_chars"] = args.max_chars
        if args.on or args.off or args.max_chars is not None:
            _write(config, settings)
        else:
            settings["enabled"] = settings["enabled"] is True
        settings.pop("private_peer", None)  # Never print the configured chat identifier.
        print(json.dumps(settings, allow_nan=False))
        return 0
    except (OSError, ValueError) as exc:
        parser.exit(2, f"toggle_rag: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
