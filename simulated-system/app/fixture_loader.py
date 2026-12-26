"""Loads fixture artifacts from an external directory, strictly.

The directory comes from FIXTURE_DIR. There is no default and no fallback. It must be
an absolute path that resolves (symlinks followed) to a directory outside this
application's own folder and outside the repository checkout, and each artifact file
is resolved and checked the same way before it is opened. Files are strict JSON:
UTF-8, size-capped, no duplicate keys, no NaN or Infinity, an object at the top.

Errors name a fixture id, a file name or a field path, never a value from a file, and
none of them chains the underlying exception, so a private value cannot ride along.
"""

import json
import math
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.config import get_settings
from app.fixture_engine import (
    DeploySpec,
    FixtureArtifact,
    Marker,
    Op,
    Phase,
    Series,
    ServiceSpec,
    Weighted,
)

MAX_FILE_BYTES = 2_000_000
FIXTURE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

APP_ROOT = Path(__file__).resolve().parent.parent
_CHECKOUT = APP_ROOT.parent
FORBIDDEN_ROOTS = tuple({APP_ROOT, *([_CHECKOUT] if (_CHECKOUT / ".git").exists() else [])})


FIELD_NAMES = frozenset(
    {"schema", "schema_id"}
    | {
        name
        for model in (FixtureArtifact, DeploySpec, Marker, Op, Phase, ServiceSpec, Series, Weighted)
        for name in model.model_fields
    }
)


class FixtureError(Exception):
    """A fixture could not be loaded. The message never contains file contents."""


def _inside_forbidden(path: Path) -> bool:
    return any(path.is_relative_to(root) for root in FORBIDDEN_ROOTS)


def fixture_dir(raw: str | None = None) -> Path:
    raw = raw if raw is not None else get_settings().fixture_dir
    if not raw:
        raise FixtureError("no fixture directory is configured (FIXTURE_DIR); there is no default")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise FixtureError("the fixture directory must be an absolute path")
    resolved: Path | None = None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise FixtureError("the fixture directory does not exist or cannot be resolved")
    if _inside_forbidden(resolved):
        raise FixtureError("the fixture directory resolves to a location inside the application or repository")
    if not resolved.is_dir():
        raise FixtureError("the fixture path is not a directory")
    return resolved


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate key")
        seen[key] = value
    return seen


def _reject_constant(_name: str) -> Any:
    raise ValueError("NaN or Infinity")


def _walk(node: Any):
    yield node
    if isinstance(node, dict):
        for child in node.values():
            yield from _walk(child)
    elif isinstance(node, list):
        for child in node:
            yield from _walk(child)


def _read_json(path: Path, label: str) -> dict[str, Any]:
    problem: str | None = None
    data: Any = None
    text = ""
    try:
        size = path.stat().st_size
    except OSError:
        size, problem = 0, f"{label}: missing or unreadable"
    if problem is None and size > MAX_FILE_BYTES:
        problem = f"{label}: larger than the {MAX_FILE_BYTES}-byte limit"
    if problem is None:
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            problem = f"{label}: not readable as UTF-8"
    if problem is None:
        try:
            data = json.loads(text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            problem = f"{label}: not valid JSON (line {exc.lineno}, column {exc.colno})"
        except ValueError as exc:
            problem = f"{label}: not strict JSON ({exc})"
    if problem is not None:
        raise FixtureError(problem)
    if not isinstance(data, dict):
        raise FixtureError(f"{label}: the top level must be an object")
    if any(isinstance(v, float) and not math.isfinite(v) for v in _walk(data)):
        raise FixtureError(f"{label}: not strict JSON (non-finite number)")
    return data


def artifact_path(root: Path, fixture_id: str) -> Path:
    if not FIXTURE_ID.fullmatch(fixture_id):
        raise FixtureError("the fixture id is not a valid identifier")
    resolved: Path | None = None
    try:
        resolved = (root / f"{fixture_id}.json").resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise FixtureError(f"{fixture_id}: no such fixture")
    if _inside_forbidden(resolved):
        raise FixtureError(f"{fixture_id}: resolves to a location inside the application or repository")
    if resolved.parent != root:
        raise FixtureError(f"{fixture_id}: resolves outside the fixture directory")
    if not resolved.is_file():
        raise FixtureError(f"{fixture_id}: not a regular file")
    return resolved


def parse_artifact(data: dict[str, Any], label: str) -> FixtureArtifact:
    failure: str | None = None
    artifact: FixtureArtifact | None = None
    try:
        # JSON mode, so arrays are accepted for tuples while types stay strict.
        artifact = FixtureArtifact.model_validate_json(json.dumps(data))
    except ValidationError as exc:
        lines = []
        for item in exc.errors(include_input=False, include_url=False, include_context=False)[:10]:
            # Only schema field names and list positions are public. Anything else in a location is a key
            # the author chose (a service name, a series name, a dimension), so it is not repeated.
            path = [part if isinstance(part, int) or part in FIELD_NAMES else "<key>" for part in item["loc"]]
            path = [str(part) for part in path]
            if item["type"] == "extra_forbidden" and path:
                path[-1] = "<unexpected field>"
            lines.append(f"{'.'.join(path) or '<top level>'}: {item['type']}")
        failure = f"{label}: " + "; ".join(lines)
    if failure is not None:
        raise FixtureError(failure)
    return artifact  # type: ignore[return-value]


def load_fixture(fixture_id: str, directory: str | None = None) -> FixtureArtifact:
    root = fixture_dir(directory)
    path = artifact_path(root, fixture_id)
    artifact = parse_artifact(_read_json(path, f"{fixture_id}.json"), f"{fixture_id}.json")
    if artifact.scenario_id != fixture_id:
        raise FixtureError(f"{fixture_id}.json: scenario_id does not match the file name")
    return artifact


def list_fixture_ids(directory: str | None = None) -> list[str]:
    root = fixture_dir(directory)
    return sorted(p.stem for p in root.glob("*.json") if FIXTURE_ID.fullmatch(p.stem))
