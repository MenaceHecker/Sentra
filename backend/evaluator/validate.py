"""Human-run check of the evaluator directory.

    SENTRA_EVALUATOR_DIR=/path/outside/the/repo python -m evaluator.validate [--require-frozen]
    python -m evaluator.validate --dir /path/outside/the/repo

Prints which checks passed and, on failure, a short reason made of file names,
field paths and scenario ids only. It never prints a value from the files, so
its output is safe to paste into a chat or a log. Exit code 0 means valid, 1
means a problem, 2 means bad usage.
"""

import argparse
import sys
from collections.abc import Sequence

from evaluator.loader import EvaluatorError, validate_directory


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluator.validate", description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default=None, help="evaluator directory (default: $SENTRA_EVALUATOR_DIR)")
    parser.add_argument("--require-frozen", action="store_true", help="fail unless both files are marked frozen")
    args = parser.parse_args(argv)

    try:
        report = validate_directory(args.dir, require_frozen=args.require_frozen)
    except EvaluatorError as exc:
        print(f"INVALID: {exc}")
        return 1
    print("OK: answer keys and development decisions validate")
    print(f"  keys: {report.key_count}")
    print(f"  development decisions: {report.decision_count}")
    print(f"  frozen: {'yes' if report.frozen else 'no'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
