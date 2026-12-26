"""CLI entry point for startup and manual incremental Phase 2 indexing."""

import argparse
import json
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if not __package__:
        sys.path[:0] = [str(REPO), str(REPO / "src")]

from phase2.runtime.incremental_index import sync_incremental_index
from scripts.phase2 import verify_source as source


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-root", required=True, type=Path)
    parser.add_argument("--corpus", required=True, type=Path)
    parser.add_argument("--store-root", required=True, type=Path)
    parser.add_argument("--folder-date-from", type=source.folder_date)
    parser.add_argument("--folder-date-to", type=source.folder_date)
    parser.add_argument("--exclude-run", type=str, default=None)
    parser.add_argument("--chunk-turns", type=int, default=3)
    parser.add_argument("--profile", type=Path, help="Hook settings for single-owner history")
    parser.add_argument("--force-rebuild", action="store_true",
                        help="Explicitly replace the baseline, including a narrower scope or broken pointer")
    args = parser.parse_args(argv)
    try:
        profile = {}
        if args.profile:
            settings = json.loads(args.profile.read_text(encoding="utf-8-sig"))
            profile["private_peer"] = settings["private_peer"]
            if not profile["private_peer"]:
                raise ValueError("missing private peer")
            profile["workspace_markdown"] = settings.get("workspace_markdown")
            if "history_messages" in settings:
                profile["history_messages"] = Path(settings["history_messages"])
        result = sync_incremental_index(
            args.runs_root,
            args.corpus,
            args.store_root,
            folder_date_from=args.folder_date_from,
            folder_date_to=args.folder_date_to,
            exclude_run=args.exclude_run,
            chunk_turns=args.chunk_turns,
            force_rebuild=args.force_rebuild, **profile,
        )
    except (ValueError, TypeError, KeyError, OSError, RecursionError, RuntimeError):
        parser.exit(2, "incremental_index: invalid or unavailable input/output\n")
    # Bounded status only. Never emit source run names, paths or exception messages.
    print(json.dumps({key: result[key] for key in (
        "status", "elapsed_ms", "run_count", "message_count", "chunk_count"
    ) if key in result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
