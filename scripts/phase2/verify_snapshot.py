"""Offline integrity check. Print a digest to compare later with --expect-sha256."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

if __name__ == "__main__" and not __package__:
    repo = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(repo), str(repo / "src")]

from phase2.runtime.snapshot import current_snapshot


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store-root", required=True, type=Path)
    parser.add_argument("--expect-sha256", help="Digest saved from a previous check of this generation")
    args = parser.parse_args(argv)
    try:
        snap = current_snapshot(args.store_root)
        if not snap or snap.state["schema"] != 2:
            parser.exit(2, "offline rebuild required\n")
        digest = snap.verify()
    except (ValueError, KeyError, OSError, TypeError, sqlite3.Error):
        parser.exit(2, "snapshot verification failed\n")
    if args.expect_sha256 and digest != args.expect_sha256.lower():
        parser.exit(2, "snapshot SHA-256 mismatch\n")
    print(json.dumps({"status": "verified", "generation": snap.generation, "sha256": digest}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
