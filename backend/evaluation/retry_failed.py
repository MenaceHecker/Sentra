"""Linked reruns of attempts that did not complete.

    python evaluation/retry_failed.py --scenarios <id> ... --from-records /abs/dir/sweep-<id>.jsonl [--attempt <id> ...]

Reads an earlier sweep's records, plans one new attempt for each attempt that failed (or for those named),
and runs them as a new sweep in a new file. Each rerun names the sweep and attempt it follows. Nothing in
the earlier file is touched or replaced: a failure stays a failure, and the rerun is a separate record.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evaluation.selection import PlannedAttempt, SelectionError, load_manifest, select_attempts  # noqa: E402


def _version(value: str) -> str:
    # Imported when used, so parsing a command without it never loads the backend.
    from evaluation.collection import declared_version

    return declared_version(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from-records", required=True)
    parser.add_argument(
        "--scenarios",
        nargs="+",
        required=True,
        help="the development scenarios to rerun; checked before the file is read",
    )
    parser.add_argument("--attempt", action="append", default=None, help="only these attempt ids")
    parser.add_argument("--records-dir", default=None)
    parser.add_argument(
        "--rubric-version",
        default=None,
        type=_version,
        help="the frozen keys' rubric version, recorded with every attempt",
    )
    parser.add_argument("--backend-url", default="http://localhost:8000")
    parser.add_argument("--sse-timeout", type=float, default=600.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    # Only the manifest and the standard library are used until the selection has been accepted: no backend,
    # database or HTTP module is imported, and a held-back scenario is refused before anything else happens.
    from evaluation.records import RecordError, failed_attempts, read_records

    manifest = load_manifest()
    try:
        select_attempts(args.scenarios, repeats=1, phase=1, manifest=manifest)
    except SelectionError:
        print("REFUSED: a rerun may only name development scenarios in phase 1")
        return 2
    try:
        records = read_records(Path(args.from_records))
    except (OSError, RecordError) as exc:
        print(f"REFUSED: the records file cannot be used ({type(exc).__name__})")
        return 2
    sweep_id = next((r["sweep_id"] for r in records), None)
    failed = [
        f
        for f in failed_attempts(records)
        if f["scenario_id"] in args.scenarios and (args.attempt is None or f["attempt_id"] in args.attempt)
    ]
    if not failed:
        print("nothing to rerun")
        return 0

    plan, links = [], {}
    try:
        for index, item in enumerate(failed):
            attempts, _ = select_attempts([item["scenario_id"]], repeats=1, phase=1, manifest=manifest)
            plan.append(PlannedAttempt(attempts[0].scenario, item["repeat"]))
            links[index] = {"sweep_id": sweep_id, "attempt_id": item["attempt_id"]}
    except SelectionError:
        print("REFUSED: a rerun may only name development scenarios in phase 1")
        return 2
    # Imported after selection, so a refused id never loads the backend.
    from evaluation.collection import ran_under_current_config

    if not ran_under_current_config(records):
        print("REFUSED: that sweep ran under a different configuration, start a new sweep")
        return 2
    if args.dry_run:
        for item in failed:
            print(f"would rerun {item['scenario_id']} #{item['repeat']} (was {item['status']})")
        return 0

    import httpx
    from app.db import engine
    from app.ingestion.sim_client import SimSystemClient

    from evaluation.collection import GuardedHttp, Harness, run_sweep
    from evaluation.records import RecordWriter, resolve_records_dir

    try:
        writer = RecordWriter(resolve_records_dir(args.records_dir))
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
            outcome = run_sweep(env, plan, manifest_version=manifest["manifest_version"], rerun_of=links)
    finally:
        sim.close()
        writer.close()
    print(f"records: {writer.path}")
    return 1 if outcome["stopped"] else 0


if __name__ == "__main__":
    sys.exit(main())
