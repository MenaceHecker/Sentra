"""Which scenarios a sweep runs, decided from the frozen manifest before anything else happens.

The default is exactly the ten development scenarios, in manifest order, three repeats each. Phase 1
refuses any held-back scenario. That refusal comes first: it is checked from the manifest alone, before
a database, the simulator, an HTTP call or any external file is touched.
"""

import json
from dataclasses import dataclass
from pathlib import Path

MANIFEST_PATH = Path(__file__).resolve().parent / "scenario_manifest.json"
DEFAULT_REPEATS = 3
EXPECTED_DEVELOPMENT_COUNT = 10


class SelectionError(ValueError):
    """The requested sweep is not allowed. Nothing has been run."""


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    split: str
    origin: str  # "existing" is generated and injected; "new" is a fixture

    @property
    def kind(self) -> str:
        return "generator" if self.origin == "existing" else "fixture"


@dataclass(frozen=True)
class PlannedAttempt:
    scenario: Scenario
    repeat: int


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def select_attempts(
    requested: list[str] | None = None, *, repeats: int = DEFAULT_REPEATS, phase: int = 1, manifest: dict | None = None
) -> tuple[list[PlannedAttempt], int]:
    """The planned attempts and the manifest version. Raises SelectionError before anything runs."""
    manifest = manifest if manifest is not None else load_manifest()
    if repeats < 1:
        raise SelectionError("repeats must be at least 1")
    entries = {e["id"]: Scenario(e["id"], e["split"], e["origin"]) for e in manifest["scenarios"]}
    development = [e for e in entries.values() if e.split == "development"]

    if requested is None:
        chosen = development
        if len(chosen) != EXPECTED_DEVELOPMENT_COUNT:
            raise SelectionError(f"the manifest has {len(chosen)} development scenarios, expected exactly 10")
    else:
        if not requested:
            raise SelectionError("no scenarios were requested")
        if len(set(requested)) != len(requested):
            raise SelectionError("a scenario was requested more than once")
        unknown = [i for i in requested if i not in entries]
        if unknown:
            raise SelectionError(f"{len(unknown)} requested scenario(s) are not in the manifest")
        chosen = [entries[i] for i in requested]
        if phase == 1 and any(s.split != "development" for s in chosen):
            raise SelectionError("held-back scenarios cannot be run in phase 1")
    plan = [PlannedAttempt(s, repeat) for s in chosen for repeat in range(1, repeats + 1)]
    return plan, manifest["manifest_version"]
