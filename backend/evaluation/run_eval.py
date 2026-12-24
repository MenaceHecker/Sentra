"""Collection sweep: fresh investigations through the real user-facing path, recorded outside the repo.

    cd backend && source .venv/bin/activate
    # Backend and simulator running in evaluation mode, DATABASE_URL pointing at the dedicated evaluation
    # database, EVALUATION_MODE=true, SIM_EVAL_SETUP_TOKEN set, SENTRA_RUN_RECORDS_DIR set.
    python evaluation/run_eval.py --dry-run                 # print the plan; touches nothing
    python evaluation/run_eval.py                           # ten development scenarios x 3 repeats
    python evaluation/run_eval.py --scenarios sx-n02 --repeats 1

This collects; it does not score. It never approves, rejects or invokes an action, and never reads an
answer key. Held-back scenarios are refused in phase 1 before anything is set up or opened.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evaluation.selection import DEFAULT_REPEATS, SelectionError, select_attempts  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenarios", nargs="*", default=None, help="default: the ten development scenarios")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--phase", type=int, default=1)
    parser.add_argument(
        "--records-dir", default=None, help="absolute directory outside the repo (or SENTRA_RUN_RECORDS_DIR)"
    )
    parser.add_argument(
        "--rubric-version",
        default=None,
        type=_version,
        help="the frozen keys' rubric version, recorded with every attempt",
    )
    parser.add_argument("--backend-url", default="http://localhost:8000")
    parser.add_argument("--sse-timeout", type=float, default=600.0)
    parser.add_argument("--dry-run", action="store_true", help="print the plan and exit; nothing is touched")
    return parser


def _version(value: str) -> str:
    # Imported when used, so parsing a command without it never loads the backend.
    from evaluation.collection import declared_version

    return declared_version(value)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        plan, manifest_version = select_attempts(args.scenarios, repeats=args.repeats, phase=args.phase)
    except SelectionError as exc:
        print(f"REFUSED: {exc}")
        return 2
    if args.dry_run:
        print(f"manifest version {manifest_version}: {len(plan)} attempts")
        for attempt in plan:
            print(f"  {attempt.scenario.scenario_id} ({attempt.scenario.kind}) repeat {attempt.repeat}")
        return 0

    # Imported only now, so a refused selection never loads the backend or opens a connection.
    import httpx
    from app.db import engine
    from app.ingestion.sim_client import SimSystemClient

    from evaluation.collection import GuardedHttp, Harness, run_sweep
    from evaluation.records import RecordError, RecordWriter, resolve_records_dir

    try:
        directory = resolve_records_dir(args.records_dir)
        writer = RecordWriter(directory)
    except RecordError as exc:
        print(f"REFUSED: {exc}")
        return 2
    sim = SimSystemClient()
    try:
        with httpx.Client(base_url=args.backend_url) as client:
            env = Harness(
                engine=engine, sim=sim, http=GuardedHttp(client), writer=writer, sse_timeout_seconds=args.sse_timeout
            )
            env.rubric_version = args.rubric_version
            if env.rubric_version is None:
                print("WARNING: no --rubric-version, so these runs will be scored as unverified provenance")
            outcome = run_sweep(env, plan, manifest_version=manifest_version)
    finally:
        sim.close()
        writer.close()
    print(f"records: {writer.path}")
    for result in outcome["results"]:
        print(f"  {result['scenario_id']} #{result['repeat']}: {result['status']}")
    if outcome["stopped"]:
        print(f"STOPPED: {outcome['stopped']}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
