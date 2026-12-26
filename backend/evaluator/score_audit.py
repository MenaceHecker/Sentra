"""Citation audit ledger (docs/decision-log.md D-1 and D-3, docs/benchmark-method.md section 4).

The rules that extract references from a hypothesis are provisional. A person audits every hypothesis: the
original extraction is kept exactly as it was, corrections are appended on top of it, and an explicit sign-off
says the audit is finished. Only a complete, current sign-off makes a corrected inventory the thing citation
counts may be computed from.

The ledger holds three kinds of record per attempt:

* one `extraction`: the automatic inventory, never edited or replaced;
* any number of `correction`s: additions, deletions, field or kind changes, splits and merges;
* `signoff`s: "the audit is complete", bound to the exact inputs and to the state of the ledger it was made on.

Spans are Unicode code point offsets into the anonymized review text, half open: [start, end).

Nothing here imports the runtime, and nothing here changes a grade. This module only says what the audited
inventory is, or why there is none yet. Messages and problem codes are fixed words, so no reference text, reason
or review text is ever echoed back.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from evaluator.schemas import AnswerKey
from evaluator.score_review import HEX32, key_content_sha256, unsafe_text

AUDIT_PROTOCOL_VERSION = "1"
AUDIT_METHOD_VERSION = "1"

KINDS = ("log", "metric", "deploy", "runbook", "evidence_id")
RESOLUTIONS = ("resolved", "resolved_weak", "unresolved", "unresolved_ambiguous", "unavailable")
RECORD_TYPES = ("extraction", "correction", "signoff")

# What each correction says was wrong with the inventory. The finding has to fit the action.
FINDINGS: dict[str, tuple[str, ...]] = {
    "add": ("omitted_reference",),
    "delete": ("false_positive",),
    "change": ("wrong_kind", "wrong_fields", "wrong_resolution"),
    "split": ("wrongly_merged",),
    "merge": ("wrongly_split",),
}
# (targets, replacements) each action takes: an exact count, or a minimum when written as a tuple ("min", n).
_ARITY: dict[str, tuple[Any, Any]] = {
    "add": (0, 1),
    "delete": (("min", 1), 0),
    "change": (1, 1),
    "split": (1, ("min", 2)),
    "merge": (("min", 2), 1),
}

INPUT_BINDING_FIELDS = (
    "attempt_id",
    "scenario_id",
    "final_text_sha256",
    "review_text_sha256",
    "delivered_context_sha256",
    "anonymization_version",
    "protocol_version",
)
SIGNOFF_BINDING_FIELDS = INPUT_BINDING_FIELDS + (
    "key_content_sha256",
    "key_version",
    "keys_version",
    "rubric_version",
    "corrected_inventory_sha256",
    "ledger_revision",
)

_COMMON = ("record_type", "record_id", "seq", "attempt_id", "protocol_version", "binding")
RECORD_FIELDS: dict[str, tuple[str, ...]] = {
    "extraction": (*_COMMON, "created_at", "extractor_version", "occurrences"),
    "correction": (
        *_COMMON,
        "method_version",
        "action",
        "ruling",
        "targets",
        "replacements",
        "reason",
        "reviewer",
        "timestamp",
    ),
    "signoff": (*_COMMON, "method_version", "audit_complete", "reviewer", "timestamp"),
}
_OCCURRENCE_FIELDS = ("start", "end", "kind", "fields", "block_ids", "resolution")

_TEXT_LIMIT = 500
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_OCC_ID = re.compile(r"^e\d+$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class LedgerFileError(Exception):
    """The ledger file as a whole cannot be trusted. The message is a fixed sentence."""


class _Bad(Exception):
    """A value that does not fit the protocol. Carries a fixed problem code."""


# ---------------------------------------------------------------------------
# Hashes and bindings
# ---------------------------------------------------------------------------


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json_sha256(value: Any) -> str:
    return _sha256_text(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def delivered_context_sha256(delivered: list[dict[str, Any]] | None) -> str:
    """A hash of exactly what was delivered to the attempt. `None` means the context was not captured, which is a
    different thing from a context with no blocks and hashes differently."""
    if delivered is None:
        return _json_sha256({"available": False})
    blocks = []
    for block in delivered:
        if not isinstance(block, dict) or not all(isinstance(block.get(k), str) for k in ("block_id", "kind", "text")):
            raise ValueError("a delivered block needs a string block_id, kind and text")
        blocks.append({"block_id": block["block_id"], "kind": block["kind"], "text": block["text"]})
    return _json_sha256({"available": True, "blocks": sorted(blocks, key=lambda b: b["block_id"])})


@dataclass(frozen=True)
class AuditInputs:
    """Everything one attempt's audit is bound to. `delivered` is the list of delivered evidence blocks as
    {"block_id", "kind", "text"}, or None when the context was not captured."""

    attempt_id: str
    scenario_id: str
    final_text: str
    review_text: str
    key: AnswerKey
    keys_version: Any
    anonymization_version: str
    delivered: list[dict[str, Any]] | None

    @property
    def context_available(self) -> bool:
        return self.delivered is not None

    def basis(self) -> AuditBasis:
        return _basis_of(self)


@dataclass(frozen=True)
class AuditBasis:
    """What an audit is bound to, reduced to hashes, versions and sizes. It carries no key content, no text and
    no evidence, so it can travel inside a review packet and still be enough for the audit tool to validate a
    correction or a sign-off. `delivered_kinds` maps each delivered block id to its kind, or is None when the
    context was not captured."""

    attempt_id: str
    scenario_id: str
    final_text_sha256: str
    review_text_sha256: str
    review_text_len: int
    delivered_context_sha256: str
    delivered_kinds: dict[str, str] | None
    anonymization_version: str
    key_content_sha256: str
    key_version: Any
    keys_version: Any
    rubric_version: Any
    # A hash of the evidence as the reviewer is shown it (anonymized), made the same way as the raw-context hash.
    # It is not part of any ledger binding; it only lets the audit tool notice a packet whose displayed evidence
    # was changed after it was written. None until the packet builder fills it in.
    displayed_context_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "scenario_id": self.scenario_id,
            "final_text_sha256": self.final_text_sha256,
            "review_text_sha256": self.review_text_sha256,
            "review_text_len": self.review_text_len,
            "delivered_context_sha256": self.delivered_context_sha256,
            "delivered_kinds": self.delivered_kinds,
            "anonymization_version": self.anonymization_version,
            "key_content_sha256": self.key_content_sha256,
            "key_version": self.key_version,
            "keys_version": self.keys_version,
            "rubric_version": self.rubric_version,
            "displayed_context_sha256": self.displayed_context_sha256,
        }

    @classmethod
    def from_dict(cls, value: Any) -> AuditBasis:
        """Strict: a basis read back from a packet file is not trusted to be well formed."""
        names = ("attempt_id", "scenario_id", "final_text_sha256", "review_text_sha256", "review_text_len")
        names += ("delivered_context_sha256", "delivered_kinds", "anonymization_version", "key_content_sha256")
        names += ("key_version", "keys_version", "rubric_version", "displayed_context_sha256")
        if not isinstance(value, dict) or set(value) != set(names):
            raise ValueError("the audit basis has an unexpected shape")
        kinds = value["delivered_kinds"]
        ok = isinstance(value["attempt_id"], str) and HEX32.match(value["attempt_id"]) is not None
        ok = ok and all(isinstance(value[k], str) and value[k] for k in ("scenario_id", "anonymization_version"))
        ok = ok and all(isinstance(value[k], str) and _HEX64.match(value[k]) for k in names if k.endswith("_sha256"))
        ok = ok and isinstance(value["review_text_len"], int) and not isinstance(value["review_text_len"], bool)
        ok = ok and value["review_text_len"] >= 0
        ok = ok and (kinds is None or (isinstance(kinds, dict) and all(isinstance(k, str) for k in kinds)))
        ok = ok and (kinds is None or all(isinstance(v, str) for v in kinds.values()))
        for name in ("key_version", "keys_version", "rubric_version"):
            v = value[name]
            ok = ok and not isinstance(v, bool) and ((isinstance(v, int) and v >= 1) or (isinstance(v, str) and v))
        if not ok:
            raise ValueError("the audit basis has an unexpected value")
        return cls(**{k: value[k] for k in names})


def _basis_of(inputs: AuditInputs) -> AuditBasis:
    return AuditBasis(
        attempt_id=inputs.attempt_id,
        scenario_id=inputs.scenario_id,
        final_text_sha256=_sha256_text(inputs.final_text),
        review_text_sha256=_sha256_text(inputs.review_text),
        review_text_len=len(inputs.review_text),
        delivered_context_sha256=delivered_context_sha256(inputs.delivered),
        delivered_kinds=None if inputs.delivered is None else {b["block_id"]: b["kind"] for b in inputs.delivered},
        anonymization_version=inputs.anonymization_version,
        key_content_sha256=key_content_sha256(inputs.key),
        key_version=inputs.key.key_version,
        keys_version=inputs.keys_version,
        rubric_version=inputs.key.rubric_version,
    )


def _as_basis(source: AuditInputs | AuditBasis) -> AuditBasis:
    return source if isinstance(source, AuditBasis) else _basis_of(source)


def expected_input_binding(source: AuditInputs | AuditBasis) -> dict[str, Any]:
    """What an extraction or a correction for exactly these inputs must be bound to."""
    basis = _as_basis(source)
    return {
        "attempt_id": basis.attempt_id,
        "scenario_id": basis.scenario_id,
        "final_text_sha256": basis.final_text_sha256,
        "review_text_sha256": basis.review_text_sha256,
        "delivered_context_sha256": basis.delivered_context_sha256,
        "anonymization_version": basis.anonymization_version,
        "protocol_version": AUDIT_PROTOCOL_VERSION,
    }


def expected_signoff_binding(
    source: AuditInputs | AuditBasis, inventory_sha256: str, ledger_revision: int
) -> dict[str, Any]:
    """What a sign-off made on this exact ledger state, for these exact inputs and this exact key, must carry."""
    basis = _as_basis(source)
    return {
        **expected_input_binding(basis),
        "key_content_sha256": basis.key_content_sha256,
        "key_version": basis.key_version,
        "keys_version": basis.keys_version,
        "rubric_version": basis.rubric_version,
        "corrected_inventory_sha256": inventory_sha256,
        "ledger_revision": ledger_revision,
    }


# ---------------------------------------------------------------------------
# Reference fields and identity
# ---------------------------------------------------------------------------


def _clean(value: Any, *, fold: bool) -> str | None:
    """Whitespace collapsed, and case folded where the kind of text is case-insensitive. None stays None. A blank
    string is not the same as no value, so it is refused."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Bad("field_type")
    out = " ".join(value.split())
    if not out or len(out) > _TEXT_LIMIT:
        raise _Bad("field_value")
    return out.casefold() if fold else out


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Bad("field_type")
    return value


def canonical_fields(kind: str, fields: Any) -> dict[str, Any]:
    """The frozen canonical form of a reference's fields. Two references with the same kind and canonical fields
    are one distinct reference. Every key of the kind is always present, None when not given."""
    if kind not in KINDS:
        raise _Bad("kind_invalid")
    if not isinstance(fields, dict):
        raise _Bad("fields_not_object")
    allowed = {
        "log": {"timestamp", "message"},
        "metric": {"metric", "window", "value"},
        "deploy": {"sha", "version"},
        "runbook": {"title", "lines"},
        "evidence_id": {"evidence_id"},
    }[kind]
    if set(fields) - allowed:
        raise _Bad("fields_unknown_key")
    out: dict[str, Any]
    if kind == "log":
        out = {
            "timestamp": _clean(fields.get("timestamp"), fold=False),
            "message": _clean(fields.get("message"), fold=True),
        }
    elif kind == "metric":
        window = fields.get("window")
        if window is not None:
            if not isinstance(window, list | tuple) or len(window) != 2:
                raise _Bad("window_invalid")
            window = [_clean(window[0], fold=False), _clean(window[1], fold=False)]
            if None in window:
                raise _Bad("window_invalid")
        out = {
            "metric": _clean(fields.get("metric"), fold=True),
            "window": window,
            "value": _clean(fields.get("value"), fold=True),
        }
        if out["metric"] is None:
            raise _Bad("metric_name_missing")
    elif kind == "deploy":
        out = {"sha": _clean(fields.get("sha"), fold=True), "version": _clean(fields.get("version"), fold=True)}
        if out["sha"] is not None and not _SHA.match(out["sha"]):
            raise _Bad("sha_invalid")
    elif kind == "runbook":
        lines = fields.get("lines")
        if lines is not None:
            if not isinstance(lines, list | tuple) or len(lines) != 2:
                raise _Bad("lines_invalid")
            lines = [_int(lines[0]), _int(lines[1])]
            if lines[0] < 1 or lines[1] < lines[0]:
                raise _Bad("lines_invalid")
        out = {"title": _clean(fields.get("title"), fold=True), "lines": lines}
    else:
        out = {"evidence_id": _clean(fields.get("evidence_id"), fold=True)}
        if out["evidence_id"] is None or not _UUID.match(out["evidence_id"]):
            raise _Bad("evidence_id_invalid")
    if all(v is None for v in out.values()):
        raise _Bad("fields_empty")
    return out


def try_canonical_fields(kind: str, fields: Any) -> dict[str, Any] | None:
    """`canonical_fields`, or None when the fields do not fit the ledger's format."""
    try:
        return canonical_fields(kind, fields)
    except _Bad:
        return None


def reference_id(kind: str, canonical: dict[str, Any]) -> str:
    """Identity of a distinct reference: its kind and canonical fields, and nothing about where it appears."""
    return "ref-" + _json_sha256([kind, canonical])[:16]


# ---------------------------------------------------------------------------
# Occurrences and the corrected inventory
# ---------------------------------------------------------------------------


def _occurrence(spec: Any, *, text_len: int, delivered: dict[str, str] | None, with_id: bool) -> dict[str, Any]:
    """One occurrence of a reference in the review text, checked and normalized."""
    expected = (("occ_id",) if with_id else ()) + _OCCURRENCE_FIELDS
    if not isinstance(spec, dict) or set(spec) != set(expected):
        raise _Bad("occurrence_shape")
    start, end = _int(spec["start"]), _int(spec["end"])
    if not 0 <= start < end <= text_len:
        raise _Bad("span_invalid")
    kind = spec["kind"]
    canon = canonical_fields(kind, spec["fields"])
    block_ids = spec["block_ids"]
    if (
        not isinstance(block_ids, list)
        or not all(isinstance(b, str) for b in block_ids)
        or len(set(block_ids)) != len(block_ids)
    ):
        raise _Bad("block_ids_invalid")
    resolution = spec["resolution"]
    if resolution not in RESOLUTIONS:
        raise _Bad("resolution_invalid")
    if delivered is None:
        # Without the captured context nothing can be matched, and a guess is not allowed.
        if resolution != "unavailable" or block_ids:
            raise _Bad("context_unavailable_needs_unavailable")
    else:
        if resolution == "unavailable":
            raise _Bad("unavailable_but_context_captured")
        for b in block_ids:
            if b not in delivered:
                raise _Bad("block_not_delivered")
            if kind != "evidence_id" and delivered[b] != kind:
                raise _Bad("block_kind_mismatch")
        if resolution in ("resolved", "resolved_weak") and not block_ids:
            raise _Bad("resolved_needs_block")
        if resolution == "unresolved" and block_ids:
            raise _Bad("unresolved_has_block")
    out = {
        "start": start,
        "end": end,
        "kind": kind,
        "fields": canon,
        "block_ids": sorted(block_ids),
        "resolution": resolution,
        "reference_id": reference_id(kind, canon),
    }
    if with_id:
        occ_id = spec["occ_id"]
        if not isinstance(occ_id, str) or not _OCC_ID.match(occ_id):
            raise _Bad("occ_id_invalid")
        out["occ_id"] = occ_id
    return out


def _same_content(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return all(a[k] == b[k] for k in ("start", "end", "kind", "fields", "block_ids", "resolution"))


def inventory_sha256(inventory: list[dict[str, Any]]) -> str:
    """The corrected inventory's hash. It covers content only, not the names corrections gave their occurrences,
    so the same inventory reached by a different route hashes the same."""
    rows = sorted(
        ([o["start"], o["end"], o["kind"], o["fields"], o["block_ids"], o["resolution"]] for o in inventory),
        key=lambda r: json.dumps(r, sort_keys=True),
    )
    return _json_sha256(rows)


def distinct_references(inventory: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per distinct reference (same kind and canonical fields), keeping every occurrence."""
    grouped: dict[str, dict[str, Any]] = {}
    for occ in sorted(inventory, key=lambda o: (o["start"], o["end"], o["reference_id"])):
        entry = grouped.setdefault(
            occ["reference_id"],
            {
                "reference_id": occ["reference_id"],
                "kind": occ["kind"],
                "fields": occ["fields"],
                "resolution": occ["resolution"],
                "block_ids": occ["block_ids"],
                "occurrences": [],
            },
        )
        entry["occurrences"].append({"start": occ["start"], "end": occ["end"]})
    return list(grouped.values())


def _arity_ok(want: Any, have: int) -> bool:
    return have >= want[1] if isinstance(want, tuple) else have == want


def _apply(
    extraction: dict[str, Any], corrections: list[dict[str, Any]], inputs: AuditBasis
) -> tuple[list[dict[str, Any]], list[str]]:
    """The inventory after every correction, applied in order. Any correction that cannot be applied makes the
    whole inventory unusable: a half-applied ledger is never offered as a result."""
    delivered = inputs.delivered_kinds
    text_len = inputs.review_text_len
    live: dict[str, dict[str, Any]] = {}
    try:
        for spec in extraction["occurrences"]:
            occ = _occurrence(spec, text_len=text_len, delivered=delivered, with_id=True)
            if occ["occ_id"] in live:
                raise _Bad("duplicate_occurrence_id")
            live[occ["occ_id"]] = occ
    except _Bad as exc:
        return [], [f"extraction:{exc}"]
    for rec in corrections:
        try:
            _apply_one(rec, live, text_len, delivered)
        except _Bad as exc:
            return [], [f"correction:{exc}"]
    inventory = list(live.values())
    seen: dict[tuple[int, int, str], int] = {}
    by_identity: dict[str, tuple[str, list[str]]] = {}
    for occ in inventory:
        key = (occ["start"], occ["end"], occ["reference_id"])
        seen[key] = seen.get(key, 0) + 1
        ruling = (occ["resolution"], occ["block_ids"])
        if by_identity.setdefault(occ["reference_id"], ruling) != ruling:
            return [], ["inventory:conflicting_rulings_for_one_reference"]
    if any(n > 1 for n in seen.values()):
        return [], ["inventory:duplicate_occurrence"]
    return inventory, []


def _apply_one(
    rec: dict[str, Any], live: dict[str, dict[str, Any]], text_len: int, delivered: dict[str, str] | None
) -> None:
    action = rec["action"]
    if action not in FINDINGS:
        raise _Bad("action_invalid")
    if rec["ruling"] not in FINDINGS[action]:
        raise _Bad("ruling_does_not_fit_action")
    targets, replacements = rec["targets"], rec["replacements"]
    if (
        not isinstance(targets, list)
        or not all(isinstance(t, str) for t in targets)
        or len(set(targets)) != len(targets)
    ):
        raise _Bad("targets_invalid")
    if not isinstance(replacements, list):
        raise _Bad("replacements_invalid")
    want_targets, want_replacements = _ARITY[action]
    if not _arity_ok(want_targets, len(targets)) or not _arity_ok(want_replacements, len(replacements)):
        raise _Bad("wrong_number_of_targets_or_replacements")
    if any(t not in live for t in targets):
        raise _Bad("target_not_live")
    new = [_occurrence(r, text_len=text_len, delivered=delivered, with_id=False) for r in replacements]
    old = [live[t] for t in targets]
    if action == "change" and _same_content(old[0], new[0]):
        raise _Bad("change_is_a_no_op")
    if action == "split" and not all(old[0]["start"] <= n["start"] and n["end"] <= old[0]["end"] for n in new):
        raise _Bad("split_outside_target")
    if action == "merge" and not (
        new[0]["start"] <= min(o["start"] for o in old) and new[0]["end"] >= max(o["end"] for o in old)
    ):
        raise _Bad("merge_does_not_cover_targets")
    for t in targets:
        del live[t]
    for i, occ in enumerate(new):
        occ["occ_id"] = f"{rec['record_id']}.{i}"
        live[occ["occ_id"]] = occ


# ---------------------------------------------------------------------------
# Record shape
# ---------------------------------------------------------------------------


def _timestamp_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _nonblank(value: Any, limit: int = 2000) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def record_problems(record: Any) -> list[str]:
    """Why a record is not complete or well formed, as fixed codes. Checks shape only, never staleness."""
    if not isinstance(record, dict):
        return ["not_an_object"]
    rtype = record.get("record_type")
    if rtype not in RECORD_TYPES:
        return ["record_type_invalid"]
    problems = [f"missing:{f}" for f in RECORD_FIELDS[rtype] if f not in record]
    problems += ["unknown_field" for f in record if f not in RECORD_FIELDS[rtype]][:1]
    if problems:
        return problems
    if not (isinstance(record["record_id"], str) and HEX32.match(record["record_id"])):
        problems.append("record_id_invalid")
    if isinstance(record["seq"], bool) or not isinstance(record["seq"], int) or record["seq"] < 1:
        problems.append("seq_invalid")
    if not (isinstance(record["attempt_id"], str) and HEX32.match(record["attempt_id"])):
        problems.append("attempt_id_invalid")
    wanted = INPUT_BINDING_FIELDS if rtype != "signoff" else SIGNOFF_BINDING_FIELDS
    binding = record["binding"]
    if not isinstance(binding, dict) or set(binding) != set(wanted):
        problems.append("binding_incomplete")
    elif binding["protocol_version"] != record["protocol_version"]:
        problems.append("protocol_version_disagrees_with_binding")
    elif rtype == "signoff" and (
        isinstance(binding["ledger_revision"], bool)
        or not isinstance(binding["ledger_revision"], int)
        or binding["ledger_revision"] < 0
    ):
        problems.append("binding_value_invalid")
    if rtype == "extraction":
        if not _timestamp_ok(record["created_at"]):
            problems.append("timestamp_invalid")
        if not _nonblank(record["extractor_version"], 64):
            problems.append("extractor_version_invalid")
        if not isinstance(record["occurrences"], list):
            problems.append("occurrences_invalid")
    else:
        if record["method_version"] != AUDIT_METHOD_VERSION:
            problems.append("method_version_invalid")
        if not _timestamp_ok(record["timestamp"]):
            problems.append("timestamp_invalid")
        if not _nonblank(record["reviewer"], 200):
            problems.append("reviewer_missing")
        if rtype == "correction":
            if not _nonblank(record["reason"]):
                problems.append("reason_missing")
            if not isinstance(record["action"], str) or not isinstance(record["ruling"], str):
                problems.append("action_or_ruling_invalid")
        elif record["audit_complete"] is not True:
            problems.append("audit_complete_not_true")
    return problems


def _same(value: Any, wanted: Any) -> bool:
    """Equal and of the same type, so True is not 1, 1.0 is not 1 and False is not 0."""
    return type(value) is type(wanted) and value == wanted


def _stale(binding: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    return [f for f in expected if f not in binding or not _same(binding[f], expected[f])]


# ---------------------------------------------------------------------------
# The audit state of one attempt
# ---------------------------------------------------------------------------


@dataclass
class AuditState:
    """Where one attempt's audit stands.

    `status` is `pending` (nothing wrong, no sign-off yet), `rejected_incomplete`, `rejected_stale` or `complete`.
    `corrected_inventory` and `distinct` are filled only when the status is `complete`. `working_inventory` is the
    ledger as it stands so far when it can be worked out, for the person doing the audit. It is not a result."""

    status: str
    problems: list[str] = field(default_factory=list)
    stale_fields: list[str] = field(default_factory=list)
    ledger_revision: int | None = None
    signoff_id: str | None = None
    working_inventory: list[dict[str, Any]] | None = None
    corrected_inventory: list[dict[str, Any]] | None = None
    distinct: list[dict[str, Any]] | None = None
    corrected_inventory_sha256: str | None = None


def _classify(records: list[Any]) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Split a ledger into its record types and run the shape checks that decide whether it can be read at all.
    Superseded sign-offs are set aside unread: only the latest one is ever looked at."""
    problems: list[str] = []
    extractions: list[dict] = []
    corrections: list[dict] = []
    signoffs: list[dict] = []
    for rec in records:
        rtype = rec.get("record_type") if isinstance(rec, dict) else None
        if rtype == "signoff":
            signoffs.append(rec)
        elif rtype == "extraction":
            extractions.append(rec)
        elif rtype == "correction":
            corrections.append(rec)
        else:
            problems.append("record_type_invalid")
    ordered = [r for r in signoffs if isinstance(r.get("seq"), int) and not isinstance(r.get("seq"), bool)]
    ordered.sort(key=lambda r: r["seq"])
    latest = ordered[-1:] if len(ordered) == len(signoffs) else signoffs[-1:]
    for rec in [*extractions, *corrections, *latest]:
        problems += [f"{rec['record_type']}:{p}" for p in record_problems(rec)]
    return extractions, corrections, latest, problems


def check_audit(records: list[Any], source: AuditInputs | AuditBasis) -> AuditState:
    """The audit state of one attempt, from its ledger records and the exact inputs it is judged against.

    The order is fixed: shape first, then whether the records still match the inputs, then whether the
    corrections can be applied, then the sign-off. A rejected record is never worked around: no earlier
    sign-off, per-reference decision or automatic reading takes its place."""
    inputs = _as_basis(source)
    if not records:
        return AuditState("pending", ["no_records"])
    extractions, corrections, signoffs, problems = _classify(records)
    if problems:
        return AuditState("rejected_incomplete", sorted(set(problems)))
    # Only the records that were read count here. A superseded sign-off is set aside unread.
    read = [*extractions, *corrections, *signoffs]
    if len({r["record_id"] for r in read}) != len(read):
        return AuditState("rejected_incomplete", ["duplicate_record_id"])
    if len({r["seq"] for r in read}) != len(read):
        return AuditState("rejected_incomplete", ["duplicate_seq"])
    if not extractions:
        return AuditState("rejected_incomplete", ["no_extraction"])
    if len(extractions) > 1:
        return AuditState("rejected_incomplete", ["duplicate_extraction"])
    extraction = extractions[0]
    corrections.sort(key=lambda r: r["seq"])
    if any(c["seq"] < extraction["seq"] for c in corrections):
        return AuditState("rejected_incomplete", ["correction_before_extraction"])

    expected = expected_input_binding(inputs)
    stale: set[str] = set()
    for rec in [extraction, *corrections]:
        stale.update(_stale(rec["binding"], expected))
        if rec["attempt_id"] != inputs.attempt_id:
            stale.add("attempt_id")
    revision = max((c["seq"] for c in corrections), default=0)
    if stale:
        return AuditState("rejected_stale", stale_fields=sorted(stale), ledger_revision=revision)

    inventory, problems = _apply(extraction, corrections, inputs)
    if problems:
        return AuditState("rejected_incomplete", problems, ledger_revision=revision)
    digest = inventory_sha256(inventory)
    state = AuditState(
        "pending", ledger_revision=revision, working_inventory=inventory, corrected_inventory_sha256=digest
    )
    if not signoffs:
        state.problems = ["no_signoff"]
        return state

    signoff = signoffs[0]
    state.signoff_id = signoff["record_id"]
    stale = set(_stale(signoff["binding"], expected_signoff_binding(inputs, digest, revision)))
    if signoff["attempt_id"] != inputs.attempt_id:
        stale.add("attempt_id")
    if signoff["seq"] <= max(revision, extraction["seq"]):
        # A sign-off placed before the extraction or before the last correction cannot have seen it, whatever its
        # binding claims.
        stale.add("ledger_revision")
    if stale:
        state.status, state.stale_fields = "rejected_stale", sorted(stale)
        return state
    state.status = "complete"
    state.corrected_inventory = inventory
    state.distinct = distinct_references(inventory)
    return state


def signoff_binding(records: list[Any], source: AuditInputs | AuditBasis) -> dict[str, Any] | None:
    """The binding a sign-off made now must carry, or None while the ledger cannot be worked out (nothing
    recorded yet, or something rejected). This is how the audit tool and the tests build a sign-off."""
    basis = _as_basis(source)
    state = check_audit([r for r in records if not (isinstance(r, dict) and r.get("record_type") == "signoff")], basis)
    if state.working_inventory is None or state.corrected_inventory_sha256 is None or state.ledger_revision is None:
        return None
    return expected_signoff_binding(basis, state.corrected_inventory_sha256, state.ledger_revision)


# ---------------------------------------------------------------------------
# The ledger file
# ---------------------------------------------------------------------------


def load_ledger(path: str | Path | None) -> dict[str, list[dict[str, Any]]]:
    """Read an append-only ledger, grouped by attempt in the order records were written.

    Only what has to be true for the file to mean anything is checked here: every line is an object with a
    record id, a strictly increasing sequence number, an attempt id and a known type. A record that is merely
    incomplete is kept and rejected when its attempt is audited. No path means no ledger yet."""
    if path is None:
        return {}
    try:
        data = Path(path).read_bytes()
    except OSError:
        raise LedgerFileError("the ledger file could not be read") from None
    return parse_ledger(data)


def parse_ledger(data: bytes) -> dict[str, list[dict[str, Any]]]:
    """`load_ledger` for bytes already read, so a caller can hash exactly what was parsed."""
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raise LedgerFileError("the ledger file could not be read") from None
    grouped: dict[str, list[dict[str, Any]]] = {}
    ids: set[str] = set()
    last_seq = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            raise LedgerFileError("the ledger file has a line that is not JSON") from None
        if unsafe_text(rec):
            raise LedgerFileError("the ledger file has a line with text that cannot be used")
        if not isinstance(rec, dict):
            raise LedgerFileError("the ledger file has a line that is not an object")
        rid, seq, attempt = rec.get("record_id"), rec.get("seq"), rec.get("attempt_id")
        if not (isinstance(rid, str) and HEX32.match(rid)):
            raise LedgerFileError("the ledger file has a record with an invalid record id")
        if rid in ids:
            raise LedgerFileError("the ledger file repeats a record id")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= last_seq:
            raise LedgerFileError("the ledger file has a sequence number that does not increase")
        if not (isinstance(attempt, str) and HEX32.match(attempt)):
            raise LedgerFileError("the ledger file has a record with an invalid attempt id")
        if rec.get("record_type") not in RECORD_TYPES:
            raise LedgerFileError("the ledger file has a record with an unknown type")
        ids.add(rid)
        last_seq = seq
        grouped.setdefault(attempt, []).append(rec)
    return grouped
