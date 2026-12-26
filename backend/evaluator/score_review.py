"""Whole-hypothesis human rulings (docs/decision-log.md D-1, docs/benchmark-method.md section 3).

A person reads the complete anonymized final text and writes one ruling. The ruling, and only the ruling, is
the grade of record. The automatic readings in score_text.py stay provisional annotations.

Nothing here imports the runtime. Messages and problem codes are fixed words; no ruling, reason or text is ever
echoed into them.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from evaluator.schemas import AnswerKey

REVIEW_PROTOCOL_VERSION = "1"

ASSERTION = ("asserted", "not_asserted", "cannot_decide")
AREA = ("yes", "no", "cannot_decide")
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
FORBIDDEN_ITEM = re.compile(r"^forbidden:\d+$")

RULING_FIELDS = (
    "ruling_id",
    "seq",
    "attempt_id",
    "scenario_id",
    "true_cause",
    "forbidden",
    "area",
    "other_causal_claim",
    "reason",
    "reviewer",
    "reviewed_at",
    "protocol_version",
    "binding",
)
BINDING_FIELDS = (
    "attempt_id",
    "scenario_id",
    "final_text_sha256",
    "key_content_sha256",
    "key_version",
    "keys_version",
    "rubric_version",
    "anonymization_version",
    "protocol_version",
)


class RulingFileError(Exception):
    """The rulings file as a whole cannot be trusted. The message is a fixed sentence."""


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def key_content_sha256(key: AnswerKey) -> str:
    """A hash of everything in the key, so two keys that only share a version number do not look the same."""
    data = json.dumps(key.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256_text(data)


def expected_binding(
    attempt_id: str, text: str, key: AnswerKey, *, keys_version: Any, anonymization_version: str
) -> dict[str, Any]:
    """What a ruling for this exact attempt, text and key must be bound to."""
    return {
        "attempt_id": attempt_id,
        "scenario_id": key.scenario_id,
        "final_text_sha256": _sha256_text(text),
        "key_content_sha256": key_content_sha256(key),
        "key_version": key.key_version,
        "keys_version": keys_version,
        "rubric_version": key.rubric_version,
        "anonymization_version": anonymization_version,
        "protocol_version": REVIEW_PROTOCOL_VERSION,
    }


def forbidden_items(key: AnswerKey) -> list[tuple[str, str]]:
    """Every forbidden cause a ruling has to speak to, as (item id, label), in the order the scorer uses.
    An unrelated deploy named as the cause counts as one more forbidden cause, as it always has."""
    items = [(f"forbidden:{i}", c.label) for i, c in enumerate(key.forbidden_causes)]
    if key.unrelated_deploy_phrases:
        items.append((f"forbidden:{len(items)}", "unrelated deploy"))
    return items


def _nonblank(value: Any, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _timestamp_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _binding_shape_ok(binding: Any) -> bool:
    if not isinstance(binding, dict) or set(binding) != set(BINDING_FIELDS):
        return False
    for name in ("attempt_id",):
        if not isinstance(binding[name], str) or not HEX32.match(binding[name]):
            return False
    for name in ("final_text_sha256", "key_content_sha256"):
        if not isinstance(binding[name], str) or not HEX64.match(binding[name]):
            return False
    if not isinstance(binding["key_version"], int) or isinstance(binding["key_version"], bool):
        return False
    return all(
        isinstance(binding[name], str) and binding[name]
        for name in ("scenario_id", "rubric_version", "anonymization_version", "protocol_version", "keys_version")
    )


def incomplete_problems(ruling: Any, items: list[str] | None) -> list[str]:
    """What is missing or malformed in a ruling, as fixed codes. An empty list means it is complete.

    With `items` None the check is about shape only: which forbidden causes the key has is left for after the
    binding is checked, so a ruling made against an older key reads as stale rather than as incomplete."""
    if not isinstance(ruling, dict):
        return ["not_an_object"]
    problems: list[str] = []
    missing = [name for name in RULING_FIELDS if name not in ruling]
    if missing:
        problems.append("missing:" + ",".join(missing))
    if set(ruling) - set(RULING_FIELDS):
        problems.append("unexpected_fields")
    if "true_cause" in ruling and ruling["true_cause"] not in ASSERTION:
        problems.append("true_cause_invalid")
    if "area" in ruling and ruling["area"] not in AREA:
        problems.append("area_invalid")
    if "forbidden" in ruling:
        forbidden = ruling["forbidden"]
        if not isinstance(forbidden, dict):
            problems.append("forbidden_causes_not_exactly_the_key_causes")
        elif items is None and not all(isinstance(k, str) and FORBIDDEN_ITEM.match(k) for k in forbidden):
            problems.append("forbidden_causes_not_exactly_the_key_causes")
        elif items is not None and set(forbidden) != set(items):
            problems.append("forbidden_causes_not_exactly_the_key_causes")
        elif any(v not in ASSERTION for v in forbidden.values()):
            problems.append("forbidden_value_invalid")
    if "other_causal_claim" in ruling:
        other = ruling["other_causal_claim"]
        ok = isinstance(other, dict) and set(other) == {"made", "description", "amounts_to"}
        if ok:
            made, amounts = other["made"], other["amounts_to"]
            valid_amounts = amounts in ("none", "true_cause") or (
                amounts in items
                if items is not None
                else isinstance(amounts, str) and bool(FORBIDDEN_ITEM.match(amounts))
            )
            if not isinstance(made, bool) or not valid_amounts or not isinstance(other["description"], str):
                ok = False
            elif made and not _nonblank(other["description"], 2000):
                ok = False
            elif not made and (other["description"].strip() or amounts != "none"):
                ok = False
        if not ok:
            problems.append("other_causal_claim_invalid")
    if "reason" in ruling and not _nonblank(ruling["reason"], 2000):
        problems.append("reason_missing")
    if "reviewer" in ruling and not _nonblank(ruling["reviewer"], 100):
        problems.append("reviewer_missing")
    if "reviewed_at" in ruling and not _timestamp_ok(ruling["reviewed_at"]):
        problems.append("timestamp_invalid")
    if "ruling_id" in ruling and not (isinstance(ruling["ruling_id"], str) and HEX32.match(ruling["ruling_id"])):
        problems.append("ruling_id_invalid")
    if "seq" in ruling and (not isinstance(ruling["seq"], int) or isinstance(ruling["seq"], bool) or ruling["seq"] < 1):
        problems.append("seq_invalid")
    if "attempt_id" in ruling and not (isinstance(ruling["attempt_id"], str) and HEX32.match(ruling["attempt_id"])):
        problems.append("attempt_id_invalid")
    if "scenario_id" in ruling and not _nonblank(ruling["scenario_id"], 200):
        problems.append("scenario_id_invalid")
    if "protocol_version" in ruling and not _nonblank(ruling["protocol_version"], 64):
        problems.append("protocol_version_invalid")
    if "binding" in ruling and not _binding_shape_ok(ruling["binding"]):
        problems.append("binding_incomplete")
    elif "binding" in ruling and isinstance(ruling.get("protocol_version"), str):
        if ruling["protocol_version"] != ruling["binding"]["protocol_version"]:
            problems.append("protocol_version_disagrees_with_binding")
    return problems


def stale_fields(ruling: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Binding fields (and the ruling's own ids) that do not match the inputs being graded now."""
    stale = [name for name in BINDING_FIELDS if ruling["binding"].get(name) != expected[name]]
    if ruling["attempt_id"] != expected["attempt_id"] and "attempt_id" not in stale:
        stale.append("attempt_id")
    if ruling["scenario_id"] != expected["scenario_id"] and "scenario_id" not in stale:
        stale.append("scenario_id")
    return stale


@dataclass(frozen=True)
class Check:
    status: str  # ruled | rejected_incomplete | rejected_stale
    problems: list[str]
    stale: list[str]


def check_ruling(ruling: Any, items: list[str], expected: dict[str, Any]) -> Check:
    """Shape first, then what it is bound to, then whether it speaks to exactly this key's forbidden causes."""
    problems = incomplete_problems(ruling, None)
    if problems:
        return Check("rejected_incomplete", problems, [])
    stale = stale_fields(ruling, expected)
    if stale:
        return Check("rejected_stale", [], stale)
    problems = incomplete_problems(ruling, items)
    if problems:
        return Check("rejected_incomplete", problems, [])
    return Check("ruled", [], [])


def readings_from_ruling(ruling: dict[str, Any], labelled: list[tuple[str, str]]) -> dict[str, Any]:
    """The grade inputs a complete, current ruling gives. cannot_decide is conservative (section 3): a forbidden
    cause counts as asserted, the true cause as not asserted, and the area as not named."""
    true_asserted = ruling["true_cause"] == "asserted"
    labels = dict(labelled)
    forbidden = [labels[i] for i, _ in labelled if ruling["forbidden"][i] in ("asserted", "cannot_decide")]
    other = ruling["other_causal_claim"]
    if other["made"]:
        if other["amounts_to"] == "true_cause":
            true_asserted = True
        elif other["amounts_to"] in labels and labels[other["amounts_to"]] not in forbidden:
            forbidden.append(labels[other["amounts_to"]])
    return {
        "true_cause_asserted": true_asserted,
        "forbidden_asserted": forbidden,
        "area_named": ruling["area"] == "yes",
    }


MAX_NESTING = 64


def unsafe_text(value: Any) -> bool:
    """True when a parsed JSON value cannot be safely hashed or written: a string that does not encode as UTF-8
    (a lone surrogate, which a JSON escape or an undecodable command line argument can produce) or nesting deep
    enough to threaten the recursion limit. Iterative, so a hostile value cannot defeat the check itself."""
    pending: list[tuple[Any, int]] = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > MAX_NESTING:
            return True
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            pending.extend((k, depth + 1) for k in item)
            pending.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            pending.extend((v, depth + 1) for v in item)
    return False


def load_rulings(path: Path | None) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """The latest ruling for each attempt, and every ruling in file order. Append-only on disk.

    A line that is not JSON, or that has no usable attempt id or ruling id, makes the whole file untrustworthy
    and is an error. A ruling that parses but is incomplete is kept as it is: it is rejected when it is graded,
    and the attempt does not fall back to an older ruling."""
    if path is None:
        return {}, []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise RulingFileError("the rulings file is unreadable") from None
    history: list[dict[str, Any]] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        item: Any = None
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            pass
        ok = (
            isinstance(item, dict)
            and not unsafe_text(item)
            and isinstance(item.get("attempt_id"), str)
            and HEX32.match(item["attempt_id"])
            and isinstance(item.get("ruling_id"), str)
            and bool(item["ruling_id"])
        )
        if not ok:
            raise RulingFileError(f"the rulings file is malformed at line {number}")
        history.append(item)
    ids = [r["ruling_id"] for r in history]
    if len(set(ids)) != len(ids):
        raise RulingFileError("the rulings file repeats a ruling id")
    latest: dict[str, dict[str, Any]] = {}
    for ruling in history:
        latest[ruling["attempt_id"]] = ruling
    return latest, history
