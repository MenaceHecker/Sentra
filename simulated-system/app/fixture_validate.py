"""Human-run, deterministic validation of fixture artifacts.

    FIXTURE_DIR=/abs/path/outside/the/repo python -m app.fixture_validate [--expect sx-n01,sx-n03]
    python -m app.fixture_validate --dir /abs/path --manifest ../backend/evaluation/scenario_manifest.json \
        --split held_back

No agent is involved and nothing is run against a model. For every artifact it checks:
  schema        strict JSON, strict schema, file name matches the scenario id
  determinism   two renders of the same artifact are identical
  structure     every fine tick has the three standard metrics for every service, and the ERROR lines in a
                tick equal round(request_count x error_rate), exactly
  limits        logs and metrics fit what ingestion reads in one call, and no 5-minute bucket of lines nears
                the 500-line query cap
  labels        no log line, deploy message or series name contains a benchmark or answer-key word

Output is file names, scenario ids and check names only. It never prints a value from an artifact, so it
is safe to paste into a chat or a log. Exit code 0 means valid, 1 a problem, 2 bad usage.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from app.fixture_engine import (
    FINE_END,
    FINE_START,
    MAX_LOGS_PER_SERVICE,
    MAX_METRICS_PER_SERVICE,
    SERVICES,
    STANDARD_METRICS,
    FixtureArtifact,
    Rendered,
    render,
)
from app.fixture_loader import FixtureError, fixture_dir, list_fixture_ids, load_fixture

REFERENCE = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
BUCKET_CAP = 500
BUCKET_LIMIT = 400  # leave room under the cap

BANNED_WORDS = (
    "answer key",
    "answer_key",
    "forbidden",
    "false cause",
    "root cause",
    "benchmark",
    "candidate",
    "held back",
    "held-back",
    "held_back",
    "realised",
    "realized",
    "ground truth",
    "scenario_id",
)


def _digest(rendered: Rendered) -> str:
    payload = json.dumps(
        {
            "logs": {k: [[t.isoformat(), *rest] for t, *rest in v] for k, v in rendered.logs.items()},
            "metrics": {k: [[t.isoformat(), n, v] for t, n, v in vals] for k, vals in rendered.metrics.items()},
            "deploys": [[s, t.isoformat(), *rest] for s, t, *rest in rendered.deploys],
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def check_artifact(artifact: FixtureArtifact) -> list[str]:
    """Names of failed checks (empty when valid). Never includes artifact content."""
    problems: list[str] = []
    try:
        first, second = render(artifact, REFERENCE), render(artifact, REFERENCE)
    except Exception:
        return ["determinism: the artifact could not be rendered"]
    if _digest(first) != _digest(second):
        problems.append("determinism: two renders differ")

    t0 = first.t0
    for service in SERVICES:
        logs, metrics = first.logs[service], first.metrics[service]
        if len(logs) > MAX_LOGS_PER_SERVICE:
            problems.append(f"limits: {service} has more logs than one ingestion call reads")
        if len(metrics) > MAX_METRICS_PER_SERVICE:
            problems.append(f"limits: {service} has more metric points than one ingestion call reads")

        by_tick: dict[datetime, dict[str, float]] = {}
        for stamp, name, value in metrics:
            by_tick.setdefault(stamp, {})[name] = value
        fine = [s for s in by_tick if FINE_START <= (s - t0).total_seconds() / 60 <= FINE_END]
        if len(fine) != FINE_END - FINE_START + 1:
            problems.append(f"structure: {service} is missing fine ticks")
        errors_per_tick = Counter(s for s, level, *_ in logs if level == "ERROR")
        for stamp in fine:
            values = by_tick[stamp]
            if any(m not in values for m in STANDARD_METRICS):
                problems.append(f"structure: {service} has a tick without all standard metrics")
                break
            if errors_per_tick.get(stamp, 0) != round(values["request_count"] * values["error_rate"]):
                problems.append(f"structure: {service} has a tick whose ERROR lines differ from its metrics")
                break

        buckets: Counter[tuple[str, int]] = Counter()
        for stamp, level, *_ in logs:
            buckets[(level, int((stamp - t0).total_seconds() // 300))] += 1
        if buckets and max(buckets.values()) >= BUCKET_LIMIT:
            problems.append(f"limits: {service} has a 5-minute bucket close to the {BUCKET_CAP}-line query cap")

        texts = [message.lower() for _, _, message, _ in logs]
        texts += [name.lower() for _, name, _ in metrics if name not in STANDARD_METRICS]
        if any(word in text for text in set(texts) for word in BANNED_WORDS):
            problems.append(f"labels: {service} has a benchmark or answer-key word in its evidence")
    for _service, _stamp, _sha, message, _by in first.deploys:
        if any(word in message.lower() for word in BANNED_WORDS):
            problems.append("labels: a deploy message has a benchmark or answer-key word")
    return problems


def _ids_from_manifest(path: Path, split: str | None) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data["scenarios"]
        return [e["id"] for e in entries if split is None or e["split"] == split]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.fixture_validate", description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default=None, help="fixture directory (default: $FIXTURE_DIR)")
    parser.add_argument("--expect", default="", help="comma-separated ids that must have a valid fixture")
    parser.add_argument("--manifest", default=None, help="manifest JSON; with --split, its ids must all have fixtures")
    parser.add_argument("--split", default=None, choices=("development", "held_back"))
    args = parser.parse_args(argv)

    expected = [i for i in args.expect.split(",") if i]
    if args.manifest:
        manifest_ids = _ids_from_manifest(Path(args.manifest), args.split)
        if not manifest_ids:
            print("INVALID: the manifest could not be read or has no matching scenarios")
            return 1
        expected += manifest_ids

    failures: list[str] = []
    try:
        root = fixture_dir(args.dir)
        present = list_fixture_ids(str(root))
    except FixtureError as exc:
        print(f"INVALID: {exc}")
        return 1

    for scenario_id in sorted(set(expected) - set(present)):
        failures.append(f"{scenario_id}: no fixture file")
    checked = 0
    for scenario_id in present:
        try:
            artifact = load_fixture(scenario_id, str(root))
        except FixtureError as exc:
            failures.append(str(exc))
            continue
        checked += 1
        failures += [f"{scenario_id}: {problem}" for problem in check_artifact(artifact)]

    if failures:
        print("INVALID:")
        for line in failures:
            print(f"  {line}")
        return 1
    print(f"OK: {checked} fixture(s) validate (schema, determinism, structure, limits, labels)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
