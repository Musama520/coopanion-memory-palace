"""Score saved Phase 2 predictions against private gold."""

import argparse
from pathlib import Path
import sys


if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from phase2.eval.scorer import score_eval


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pred", type=Path, required=True)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-chars", type=int, default=1500)
    parser.add_argument("--max-p95-ms", type=float, default=500.0)
    args = parser.parse_args(argv)
    try:
        score_eval(args.pred, args.gold, args.out, max_chars=args.max_chars, max_p95_ms=args.max_p95_ms)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(2, f"score_eval: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
