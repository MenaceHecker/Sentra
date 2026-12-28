"""Collection sweep: fresh investigations through the real user-facing path, recorded outside the repo.

    cd backend && source .venv/bin/activate
    # Backend and simulator running in evaluation mode, DATABASE_URL pointing at the dedicated evaluation
    # database, EVALUATION_MODE=true, SIM_EVAL_SETUP_TOKEN set, SENTRA_RUN_RECORDS_DIR set.
    python evaluation/run_eval.py --dry-run                 # print the plan; touches nothing
    python evaluation/run_eval.py                           # ten development scenarios x 3 repeats
    python evaluation/run_eval.py --scenarios sx-n02 --repeats 1
    python evaluation/run_eval.py --resume-from /abs/dir/sweep-<id>.jsonl   # after a quota stop

This collects; it does not score. It never approves, rejects or invokes an action, and never reads an
answer key. Held-back scenarios are refused in phase 1 before anything is set up or opened.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evaluation.selection import (  # noqa: E402
    DEFAULT_REPEATS,
    PlannedAttempt,
    SelectionError,
    select_attempts,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenarios", nargs="*", default=None, help="default: the ten development scenarios")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--phase", type=int, default=1)
    parser.add_argument(
        "--resume-from",
        default=None,
        help="run what an earlier sweep left unfinished, into a new file; replaces --scenarios and --repeats",
    )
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


def _resume_plan(path: str) -> tuple[list[PlannedAttempt], dict[int, dict[str, str]], int, str]:
    """The unfinished part of an earlier sweep. Development scenarios only: the records name what to run, so a
    held-back id is refused here whatever --phase says."""
    from evaluation.records import RecordError, read_records, unfinished_slots

    try:
        records = read_records(Path(path))
        slots = unfinished_slots(records)
        sweep_id = next(r["sweep_id"] for r in records if r["type"] == "sweep_started")
    except (OSError, RecordError, KeyError, TypeError) as exc:
        raise SelectionError(f"the records file cannot be used ({type(exc).__name__})") from None
    # Checked first as one list, so a held-back id refuses the whole resume.
    names = list(dict.fromkeys(scenario for scenario, _, _ in slots))
    if not names:
        return [], {}, 0, sweep_id
    selected, version = select_attempts(names, repeats=1, phase=1)
    # Imported after selection, so a refused id never loads the backend.
    from evaluation.collection import ran_under_current_config

    if not ran_under_current_config(records):
        raise SelectionError("that sweep ran under a different configuration, start a new sweep")
    scenarios = {a.scenario.scenario_id: a.scenario for a in selected}
    plan = [PlannedAttempt(scenarios[scenario], repeat) for scenario, repeat, _ in slots]
    return plan, {i: link for i, (_, _, link) in enumerate(slots) if link}, version, sweep_id


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    links: dict[int, dict[str, str]] = {}
    resumed_from: str | None = None
    try:
        if args.resume_from:
            plan, links, manifest_version, resumed_from = _resume_plan(args.resume_from)
        else:
            plan, manifest_version = select_attempts(args.scenarios, repeats=args.repeats, phase=args.phase)
    except SelectionError as exc:
        print(f"REFUSED: {exc}")
        return 2
    if not plan:
        print("nothing left to run")
        return 0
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
    from evaluation.records import RecordError, RecordWriter, resolve_records_dir, resumed_by

    try:
        directory = resolve_records_dir(args.records_dir)
        if resumed_from:
            later = resumed_by({directory, Path(args.resume_from).resolve().parent}, resumed_from)
            if later:
                print(f"REFUSED: that sweep was already resumed by sweep-{later}.jsonl, resume the newest file")
                return 2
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
            outcome = run_sweep(env, plan, manifest_version=manifest_version, rerun_of=links, resumed_from=resumed_from)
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
