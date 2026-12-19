"""Human-run, offline builder: development decisions in, observation-only fixture artifacts out.

    SENTRA_EVALUATOR_DIR=/abs/private/dir python -m evaluator.build_fixtures --out /abs/fixtures/dir

Reads development_decisions.json through the strict loader, runs the generic candidate generators
and writes one `<scenario_id>.json` per development scenario into --out. The artifacts carry no
candidate letter, decision or key, so the simulator can load them at runtime without receiving any
answer material. --out follows the same rules as the evaluator directory: absolute, existing,
resolved outside the repository, and each file written there must stay inside it.

The report prints scenario ids only. It never prints which candidate a decision chose.
"""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from evaluator.fixture_generators import GENERATORS
from evaluator.loader import EvaluatorError, load_development_decisions, resolve_external_dir
from evaluator.schemas import DevelopmentDecisions


def build_artifacts(decisions: DevelopmentDecisions) -> dict[str, dict[str, Any]]:
    """Artifact dicts by scenario id. The fixture version is the decisions version, which keys cite."""
    built: dict[str, dict[str, Any]] = {}
    for decision in decisions.decisions:
        generator = GENERATORS.get(decision.scenario_id)
        if generator is None:
            raise EvaluatorError(f"no generator for scenario {decision.scenario_id}")
        if decision.scenario_id == "sx-n09":
            built[decision.scenario_id] = generator(
                decision.realised_candidate, decisions.decisions_version, decision.origin_service
            )
        else:
            built[decision.scenario_id] = generator(decision.realised_candidate, decisions.decisions_version)
    return built


def write_artifacts(artifacts: dict[str, dict[str, Any]], out: Path) -> list[str]:
    written = []
    for scenario_id, data in sorted(artifacts.items()):
        target = out / f"{scenario_id}.json"
        if target.is_symlink() or target.resolve().parent != out:
            raise EvaluatorError(f"{scenario_id}.json: the target is a symlink or leaves the output directory")
        # A fresh, randomly named file created exclusively, so a pre-placed name or link cannot be written through.
        descriptor, name = tempfile.mkstemp(dir=out, prefix=f".{scenario_id}.", suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=1, sort_keys=True) + "\n")
        os.replace(name, target)
        written.append(scenario_id)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluator.build_fixtures", description=__doc__.splitlines()[0])
    parser.add_argument("--dir", default=None, help="evaluator directory (default: $SENTRA_EVALUATOR_DIR)")
    parser.add_argument("--out", required=True, help="existing absolute directory outside the repository")
    parser.add_argument("--require-frozen", action="store_true")
    args = parser.parse_args(argv)
    try:
        out = resolve_external_dir(args.out)
        decisions = load_development_decisions(args.dir, require_frozen=args.require_frozen)
        written = write_artifacts(build_artifacts(decisions), out)
    except EvaluatorError as exc:
        print(f"INVALID: {exc}")
        return 1
    print(f"OK: wrote {len(written)} fixture artifact(s): {', '.join(written)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
