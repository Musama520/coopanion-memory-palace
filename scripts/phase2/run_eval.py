"""Write blind Phase 2 retrieval and injection results as JSONL."""

import argparse
from pathlib import Path
import sys


if __name__ == "__main__" and not __package__:
    repo = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(repo), str(repo / "src")]

from phase2.eval.runner import run_eval


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--store-root", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--max-chars", type=int, default=1500)
    parser.add_argument("--relevance-threshold", type=float)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        run_eval(args.questions, args.store_root, args.out, top_k=args.top_k,
                 max_chars=args.max_chars, relevance_threshold=args.relevance_threshold)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(2, f"run_eval: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
