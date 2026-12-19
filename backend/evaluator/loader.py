"""Loads and validates the evaluator-only artifacts from an external directory.

Rules, all enforced here:
  * The directory comes from an argument or SENTRA_EVALUATOR_DIR. There is no
    default and no embedded fallback.
  * It must be an absolute path that resolves (symlinks followed) to a real
    directory OUTSIDE this repository. The location is checked before any file
    is opened, so a path inside the repo is refused without being read.
  * Files are read as strict JSON: UTF-8 only, size-capped, no duplicate keys,
    no NaN or Infinity, an object at the top.
  * Every error is a short, fixed-shape message naming a file, a field path or
    a scenario id (the ids are public, from the manifest). No error ever
    repeats a value that was in the file.
"""

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from evaluator.schemas import DECISIONS_SCHEMA, KEYS_SCHEMA, DevelopmentDecisions, KeySet

ENV_VAR = "SENTRA_EVALUATOR_DIR"
KEYS_FILE = "answer_keys.json"
DECISIONS_FILE = "development_decisions.json"
MAX_FILE_BYTES = 1_000_000

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
MANIFEST_PATH = BACKEND_DIR / "evaluation" / "scenario_manifest.json"

# What the human decides, per two-service scenario: candidate letter -> service the fault starts in.
TWO_SERVICE_ORIGINS = {
    "sx-n09": {"A": "checkout-service", "B": "inventory-service", "C": "payments-service"},
}


class EvaluatorError(Exception):
    """A problem with the evaluator directory or its files. The message never contains file contents."""


@dataclass(frozen=True)
class Manifest:
    version: int
    all_ids: tuple[str, ...]
    new_development_ids: tuple[str, ...]


def load_manifest(path: Path = MANIFEST_PATH) -> Manifest:
    data = _read_strict_json(path, "scenario_manifest.json")
    manifest: Manifest | None = None
    try:
        entries = data["scenarios"]
        ids = tuple(entry["id"] for entry in entries)
        new_dev = tuple(e["id"] for e in entries if e["origin"] == "new" and e["split"] == "development")
        manifest = Manifest(version=int(data["manifest_version"]), all_ids=ids, new_development_ids=new_dev)
    except (KeyError, TypeError, ValueError):
        pass
    if manifest is None:
        raise EvaluatorError("scenario_manifest.json: unexpected shape")
    return manifest


def resolve_external_dir(raw: str | os.PathLike[str] | None = None) -> Path:
    """The evaluator directory, resolved, or an EvaluatorError saying why not (without reading anything inside it)."""
    if raw is None:
        raw = os.environ.get(ENV_VAR)
    if not raw:
        raise EvaluatorError(f"no evaluator directory configured (set {ENV_VAR}); there is no default")
    # Each failure is a fixed message raised after its handler, so no underlying error is chained.
    candidate: Path | None = None
    try:
        candidate = Path(raw).expanduser()
    except (RuntimeError, OSError):
        pass
    if candidate is None:
        raise EvaluatorError("the evaluator directory path could not be expanded")
    if not candidate.is_absolute():
        raise EvaluatorError("the evaluator directory must be an absolute path")
    resolved: Path | None = None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise EvaluatorError("the evaluator directory does not exist or cannot be resolved")
    if resolved.is_relative_to(REPO_ROOT):
        raise EvaluatorError("the evaluator directory resolves to a location inside the repository; it must be outside")
    if not resolved.is_dir():
        raise EvaluatorError("the evaluator path is not a directory")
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


def _read_strict_json(path: Path, label: str) -> dict[str, Any]:
    # Every failure is recorded as a fixed message inside the handler and raised after it, so the
    # original exception (which can hold the file's text, like JSONDecodeError.doc) is never chained.
    problem: str | None = None
    data: Any = None
    try:
        size = path.stat().st_size
    except OSError:
        size, problem = 0, f"{label}: missing or unreadable"
    if problem is None and size > MAX_FILE_BYTES:
        problem = f"{label}: larger than the {MAX_FILE_BYTES}-byte limit"
    text = ""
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
            # Only our own fixed messages (duplicate key, NaN or Infinity) get here.
            problem = f"{label}: not strict JSON ({exc})"
    if problem is not None:
        raise EvaluatorError(problem)
    if not isinstance(data, dict):
        raise EvaluatorError(f"{label}: the top level must be an object")
    for value in _walk(data):
        if isinstance(value, float) and not math.isfinite(value):
            raise EvaluatorError(f"{label}: not strict JSON (non-finite number)")
    return data


def artifact_path(root: Path, name: str) -> Path:
    """The file to read inside the resolved evaluator directory. The file itself is resolved too, so a
    symlink to somewhere in the repository (or anywhere outside the directory) is refused unread."""
    resolved: Path | None = None
    try:
        resolved = (root / name).resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise EvaluatorError(f"{name}: missing or unreadable")
    if resolved.is_relative_to(REPO_ROOT):
        raise EvaluatorError(f"{name}: resolves to a location inside the repository; it must be outside")
    if resolved.parent != root:
        raise EvaluatorError(f"{name}: resolves outside the evaluator directory")
    if not resolved.is_file():
        raise EvaluatorError(f"{name}: not a regular file")
    return resolved


def _walk(node: Any):
    yield node
    if isinstance(node, dict):
        for child in node.values():
            yield from _walk(child)
    elif isinstance(node, list):
        for child in node:
            yield from _walk(child)


def sanitize_errors(error: ValidationError, label: str) -> EvaluatorError:
    """Turns a pydantic error into field paths and error kinds only. Pydantic's own text repeats the
    offending input, which here could be a private value, so none of it is used."""
    lines = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        path = [str(part) for part in item["loc"]]
        if item["type"] == "extra_forbidden" and path:
            path[-1] = "<unexpected field>"  # the name itself is author text, so it is not repeated either
        lines.append(f"{'.'.join(path) or '<top level>'}: {item['type']}")
    shown = "; ".join(lines[:10]) + (f"; and {len(lines) - 10} more" if len(lines) > 10 else "")
    return EvaluatorError(f"{label}: {shown}")


def _parse(model: type, data: dict[str, Any], label: str) -> Any:
    failure: EvaluatorError | None = None
    result: Any = None
    try:
        result = model.model_validate(data)
    except ValidationError as exc:
        failure = sanitize_errors(exc, label)
    if failure is not None:
        raise failure  # raised outside the handler, so pydantic's error (with the input) is not chained
    return result


def _refuse_duplicates(ids: list[str], public_ids: tuple[str, ...], label: str, noun: str) -> None:
    """Names a duplicated id only if it is a public manifest id; any other came from the file, so only a count shows."""
    duplicated = {i for i in ids if ids.count(i) > 1}
    if not duplicated:
        return
    known = sorted(i for i in duplicated if i in public_ids)
    unknown = len(duplicated) - len(known)
    detail = f"scenarios {known}" if known else "scenarios"
    suffix = f" and {unknown} id(s) not in the manifest" if unknown else ""
    raise EvaluatorError(f"{label}: duplicate {noun} for {detail}{suffix}")


def load_answer_keys(
    directory: str | os.PathLike[str] | None = None, *, require_frozen: bool = False, manifest: Manifest | None = None
) -> KeySet:
    root = resolve_external_dir(directory)
    manifest = manifest or load_manifest()
    keyset: KeySet = _parse(KeySet, _read_strict_json(artifact_path(root, KEYS_FILE), KEYS_FILE), KEYS_FILE)

    if keyset.manifest_version != manifest.version:
        raise EvaluatorError(f"{KEYS_FILE}: manifest_version does not match the repository manifest")
    if require_frozen and not keyset.frozen:
        raise EvaluatorError(f"{KEYS_FILE}: not frozen")

    ids = [key.scenario_id for key in keyset.keys]
    _refuse_duplicates(ids, manifest.all_ids, KEYS_FILE, "keys")
    missing = [i for i in manifest.all_ids if i not in ids]
    extra = [i for i in ids if i not in manifest.all_ids]
    if missing:
        raise EvaluatorError(f"{KEYS_FILE}: no key for scenarios {missing}")
    if extra:
        raise EvaluatorError(f"{KEYS_FILE}: {len(extra)} key(s) for scenarios not in the manifest")

    for key in keyset.keys:
        if key.rubric_version != keyset.rubric_version:
            raise EvaluatorError(f"{KEYS_FILE}: scenario {key.scenario_id} has a different rubric_version")
        true_phrases = {p.casefold() for p in key.true_cause.match}
        forbidden_phrases = {p.casefold() for cause in key.forbidden_causes for p in cause.match}
        if true_phrases & forbidden_phrases:
            raise EvaluatorError(f"{KEYS_FILE}: scenario {key.scenario_id} shares a phrase between true and forbidden")
        if key.origin_service in key.symptom_services:
            raise EvaluatorError(f"{KEYS_FILE}: scenario {key.scenario_id} lists its origin as a symptom service")
    return keyset


def load_development_decisions(
    directory: str | os.PathLike[str] | None = None, *, require_frozen: bool = False, manifest: Manifest | None = None
) -> DevelopmentDecisions:
    root = resolve_external_dir(directory)
    manifest = manifest or load_manifest()
    decisions: DevelopmentDecisions = _parse(
        DevelopmentDecisions, _read_strict_json(artifact_path(root, DECISIONS_FILE), DECISIONS_FILE), DECISIONS_FILE
    )

    if decisions.manifest_version != manifest.version:
        raise EvaluatorError(f"{DECISIONS_FILE}: manifest_version does not match the repository manifest")
    if require_frozen and not decisions.frozen:
        raise EvaluatorError(f"{DECISIONS_FILE}: not frozen")

    ids = [d.scenario_id for d in decisions.decisions]
    expected = list(manifest.new_development_ids)
    _refuse_duplicates(ids, manifest.all_ids, DECISIONS_FILE, "decisions")
    missing = [i for i in expected if i not in ids]
    extra = [i for i in ids if i not in expected]
    if missing:
        raise EvaluatorError(f"{DECISIONS_FILE}: no decision for scenarios {missing}")
    if extra:
        raise EvaluatorError(
            f"{DECISIONS_FILE}: {len(extra)} decision(s) for scenarios that are not new development ones"
        )

    for decision in decisions.decisions:
        if decision.realised_candidate in decision.forbidden_candidates:
            raise EvaluatorError(
                f"{DECISIONS_FILE}: scenario {decision.scenario_id} forbids its own realised candidate"
            )
        if len(set(decision.forbidden_candidates)) != len(decision.forbidden_candidates):
            raise EvaluatorError(f"{DECISIONS_FILE}: scenario {decision.scenario_id} repeats a forbidden candidate")
        origins = TWO_SERVICE_ORIGINS.get(decision.scenario_id)
        if origins is not None:
            if decision.origin_service is None:
                raise EvaluatorError(f"{DECISIONS_FILE}: scenario {decision.scenario_id} needs an origin_service")
            if origins[decision.realised_candidate] != decision.origin_service:
                raise EvaluatorError(
                    f"{DECISIONS_FILE}: scenario {decision.scenario_id} origin_service disagrees with its candidate"
                )
    return decisions


@dataclass(frozen=True)
class ValidationReport:
    key_count: int
    decision_count: int
    frozen: bool


def validate_directory(
    directory: str | os.PathLike[str] | None = None, *, require_frozen: bool = False
) -> ValidationReport:
    """Everything a human-run check covers, for both files and across them. Raises EvaluatorError."""
    manifest = load_manifest()
    keyset = load_answer_keys(directory, require_frozen=require_frozen, manifest=manifest)
    decisions = load_development_decisions(directory, require_frozen=require_frozen, manifest=manifest)

    keys_by_id = {key.scenario_id: key for key in keyset.keys}
    for decision in decisions.decisions:
        key = keys_by_id[decision.scenario_id]
        if decision.origin_service is not None and key.origin_service != decision.origin_service:
            raise EvaluatorError(
                f"scenario {decision.scenario_id}: the key's origin_service disagrees with the decision"
            )
        if key.fixture_version != decisions.decisions_version:
            raise EvaluatorError(
                f"scenario {decision.scenario_id}: the key's fixture_version does not match the decisions_version"
            )
    return ValidationReport(
        key_count=len(keyset.keys),
        decision_count=len(decisions.decisions),
        frozen=keyset.frozen and decisions.frozen,
    )


__all__ = [
    "DECISIONS_SCHEMA",
    "KEYS_SCHEMA",
    "EvaluatorError",
    "Manifest",
    "ValidationReport",
    "artifact_path",
    "load_answer_keys",
    "load_development_decisions",
    "load_manifest",
    "resolve_external_dir",
    "validate_directory",
]
