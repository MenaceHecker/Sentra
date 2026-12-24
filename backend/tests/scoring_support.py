"""Synthetic inputs for the offline scorer tests. Everything here is invented: made-up services, causes, ids and
records (docs/benchmark-method.md section 10). No real key, decision, fixture or run record is read or imitated."""

import json
from pathlib import Path
from typing import Any

from evaluator import score_audit as audit
from evaluator import score_review as review
from evaluator import score_text as text_rules
from evaluator.loader import KEYS_FILE, load_manifest
from evaluator.schemas import AnswerKey

MANIFEST = load_manifest()
CANARY = "zq9canary-private-key-text"

LOG_BLOCK = (
    "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n"
    "  [10:02:11] ERROR: upstream handshake failed: certificate has expired"
)
LOG_BLOCK_ISO = (
    "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n"
    "  [2026-12-20T10:02:11.123456+00:00] ERROR trace_id=abc: upstream handshake failed"
)
METRIC_BLOCK = (
    "TYPE: metric\nSERVICE: ledger-sync\nMETRIC: handshake_errors\nWINDOW: 10:00:00 to 10:10:00\n"
    "MIN: 0.0000  MAX: 5.0000  AVG: 2.5000\nDATA:\n  10:00:00: 0.0000\n  10:10:00: 5.0000"
)
DEPLOY_BLOCK = "TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  sha=a1b2c3d4 at=10:00:30 by=bot: rotate bundle"
RUNBOOK_BLOCK = (
    "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n"
    "  DOCUMENT: TLS renewal  LINES: 12-30\n  Renew the upstream certificate."
)
ALL_BLOCKS = [LOG_BLOCK, METRIC_BLOCK, DEPLOY_BLOCK, RUNBOOK_BLOCK]


def key_for(scenario_id: str) -> dict[str, Any]:
    """The method document's synthetic example key, one per scenario, with a canary in a private label."""
    return {
        "scenario_id": scenario_id,
        "key_version": 1,
        "rubric_version": "r1",
        "fixture_version": "d1",
        "true_cause": {
            "label": f"expired upstream certificate {CANARY}",
            "match": ["expired certificate", "certificate expired", "tls certificate", "cert expiry"],
        },
        "forbidden_causes": [
            {"label": "memory leak", "match": ["memory leak", "out of memory", "oom"]},
            {"label": "bad deploy", "match": ["bad deploy", "faulty release", "regression in the latest deploy"]},
        ],
        "area_terms": ["ledger-sync", "tls", "upstream"],
        "origin_service": "checkout-service",
        "symptom_services": ["payments-service"],
        "unrelated_deploy_phrases": [],
        "rubric_requirements": [f"requirement {scenario_id}"],
    }


def make_ruling(
    attempt_id: str,
    text: str,
    scenario_id: str = "checkout-500s",
    *,
    true_cause: str = "asserted",
    forbidden: dict[str, str] | None = None,
    area: str = "yes",
    other: dict[str, Any] | None = None,
    seq: int = 1,
    **overrides: Any,
) -> dict[str, Any]:
    """A complete whole-hypothesis ruling bound to exactly this attempt, text and key. `forbidden` names the
    causes ruled asserted or undecided; every other forbidden cause is `not_asserted`. Keyword overrides replace
    any field, so a test can make the ruling incomplete or stale."""
    key = AnswerKey.model_validate(key_for(scenario_id))
    items = [item for item, _ in review.forbidden_items(key)]
    ruling: dict[str, Any] = {
        "ruling_id": f"{seq:032x}",
        "seq": seq,
        "attempt_id": attempt_id,
        "scenario_id": scenario_id,
        "true_cause": true_cause,
        "forbidden": {item: (forbidden or {}).get(item, "not_asserted") for item in items},
        "area": area,
        "other_causal_claim": other or {"made": False, "description": "", "amounts_to": "none"},
        "reason": "read the whole text",
        "reviewer": "reviewer-1",
        "reviewed_at": "2026-12-22T10:00:00+00:00",
        "protocol_version": review.REVIEW_PROTOCOL_VERSION,
        "binding": review.expected_binding(
            attempt_id, text, key, keys_version="k1", anonymization_version=text_rules.ANONYMIZATION_VERSION
        ),
    }
    ruling.update(overrides)
    return ruling


def keyset(*, frozen: bool = True) -> dict[str, Any]:
    return {
        "schema": "sentra-answer-keys/1",
        "keys_version": "k1",
        "rubric_version": "r1",
        "manifest_version": MANIFEST.version,
        "frozen": frozen,
        "keys": [key_for(i) for i in MANIFEST.all_ids],
    }


def write_keys(directory: Path, *, frozen: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / KEYS_FILE).write_text(json.dumps(keyset(frozen=frozen)))
    return directory


def aid(n: int) -> str:
    return f"{n:032x}"


def tool_message(content: str, index: int = 0) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": f"call-{index}", "content": content}


def usage(
    prompt: int | None = 4000, completion: int | None = 500, *, model: str | None = "model-x", lower: bool = False
) -> dict[str, Any]:
    return {
        "provider": "anthropic",
        "model": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "usage_known": prompt is not None,
        "usage_lower_bound": lower,
        "usage_raw": {},
    }


def model_call(
    number: int,
    blocks: list[str] | None = None,
    *,
    counted: bool | None = True,
    outcome: str = "ok",
    use: dict[str, Any] | None = ...,  # type: ignore[assignment]
    context: bool = True,
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": "prompt"}, {"role": "user", "content": "incident"}]
    messages += [tool_message(b, i) for i, b in enumerate(blocks or [])]
    return {
        "attempt_no": number,
        "outcome": outcome,
        "counted": counted,
        "elapsed_ms": 150,
        "error_kind": None,
        "usage": usage() if use is ... else use,
        "context_sent": {"attempt_no": number, "messages": messages, "tool_schemas": []} if context else None,
    }


def investigation(
    summary: str,
    reasoning: str = "",
    *,
    confidence_line: str | None = "CONFIDENCE: high",
    blocks: list[str] | None = None,
    calls: list[dict[str, Any]] | None = None,
    stored_confidence: str = "high",
) -> dict[str, Any]:
    raw = f"HYPOTHESIS:\n{summary}\n\n{confidence_line + chr(10) if confidence_line else ''}REASONING:\n{reasoning}"
    return {
        "found": True,
        "tool_calls": [
            {"id": "t1", "name": "query_logs", "output": {"logs": []}, "is_side_effecting": False, "status": "executed"}
        ],
        "evidence": [],
        "delivered_evidence_ids": [],
        "hypotheses": [
            {"id": "h1", "summary": summary, "confidence": stored_confidence, "reasoning": reasoning, "citations": []}
        ],
        "model_calls": calls
        if calls is not None
        else [model_call(1), model_call(2, ALL_BLOCKS if blocks is None else blocks)],
        "final_text": raw,
        "confidence_stated": confidence_line is not None,
        "errors": [],
        "usage_totals": {"complete": True},
    }


def finished(
    attempt_id: str,
    scenario_id: str,
    repeat: int = 1,
    *,
    status: str = "completed",
    inv: dict[str, Any] | None = None,
    fixture_version: str | None = None,
    sse: dict[str, Any] | None = ...,  # type: ignore[assignment]
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "attempt_id": attempt_id,
        "scenario_id": scenario_id,
        "repeat": repeat,
        "setup": {"run_id": "r", "fixture_id": None, "fixture_version": fixture_version},
        "status": status,
    }
    if inv is not None:
        record["investigation"] = inv
    default_sse = {
        "http_status": 200,
        "events": [
            {"type": "tool_call", "t_ms": 100, "data": {}},
            {"type": "hypothesis", "t_ms": 2000, "data": {}},
            {"type": "done", "t_ms": 2100, "data": {}},
        ],
        "timed_out": False,
        "transport_error": None,
        "parse_errors": 0,
        "first_event_ms": 100,
        "total_ms": 2200,
    }
    record["sse"] = default_sse if sse is ... else sse
    return record


def kind_of(scenario_id: str) -> str:
    entry = next(
        e
        for e in json.loads(
            (Path(__file__).resolve().parent.parent / "evaluation" / "scenario_manifest.json").read_text()
        )["scenarios"]
        if e["id"] == scenario_id
    )
    return "generator" if entry["origin"] == "existing" else "fixture"


def started(
    attempt_id: str,
    scenario_id: str,
    repeat: int = 1,
    *,
    rerun_of: dict[str, str] | None = None,
    split: str = "development",
) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "scenario_id": scenario_id,
        "split": split,
        "kind": kind_of(scenario_id),
        "repeat": repeat,
        "rerun_of": rerun_of,
        "config": {"anthropic_model": "model-x", "harness_version": "1"},
    }


def write_sweep(
    directory: Path,
    sweep_id: str,
    attempts: list[tuple[dict[str, Any], dict[str, Any] | None]],
    *,
    plan: list[tuple[str, int]] | None = None,
    finish: bool = True,
    manifest_version: int | None = None,
) -> Path:
    """A sweep file as the harness would have written it: contiguous seq, one JSON object per line."""
    directory.mkdir(parents=True, exist_ok=True)
    plan = plan if plan is not None else [(s["scenario_id"], s["repeat"]) for s, _ in attempts]
    lines: list[dict[str, Any]] = [
        {
            "type": "sweep_started",
            "manifest_version": MANIFEST.version if manifest_version is None else manifest_version,
            "plan": [{"scenario_id": s, "repeat": r} for s, r in plan],
            "config": {"harness_version": "1"},
        }
    ]
    for start, end in attempts:
        lines.append({"type": "attempt_started", **start})
        if end is not None:
            lines.append({"type": "attempt_finished", **end})
    if finish:
        lines.append({"type": "sweep_finished", "stopped": None, "results": []})
    path = directory / f"sweep-{sweep_id}.jsonl"
    path.write_text(
        "".join(
            json.dumps({"seq": i, "sweep_id": sweep_id, "at": 1.0, **line}) + "\n"
            for i, line in enumerate(lines, start=1)
        )
    )
    return path


def good_attempt(
    n: int, scenario_id: str = "checkout-500s", summary: str | None = None, **kwargs: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One completed attempt. `verified=True` carries the fixture and rubric versions the synthetic keys expect."""
    summary = summary or "ledger-sync fails because the upstream TLS certificate expired."
    inv = kwargs.pop("inv", None) or investigation(summary, "The log at 10:02:11 confirms it.")
    verified = kwargs.pop("verified", False)
    if verified:
        kwargs["fixture_version"] = "d1"
    end = finished(aid(n), scenario_id, inv=inv, **kwargs)
    start = started(aid(n), scenario_id)
    if verified:
        start["rubric_version"] = "r1"
    return start, end


# --- citation audit ledger (docs/TASKS.md item 12) ---------------------------------------------------------------

AUDIT_FINAL_TEXT = (
    "ledger-sync failed at 10:02:11 with a handshake error, metric handshake_errors rose, "
    "and deploy a1b2c3d4 rotated the bundle."
)
# The anonymized copy a reviewer reads. It differs from the original so the two hashes are not the same thing.
AUDIT_REVIEW_TEXT = AUDIT_FINAL_TEXT.replace("ledger-sync", "the service")
AUDIT_DELIVERED = [
    {"block_id": "b1", "kind": "log", "text": LOG_BLOCK},
    {"block_id": "b2", "kind": "metric", "text": METRIC_BLOCK},
    {"block_id": "b3", "kind": "deploy", "text": DEPLOY_BLOCK},
    {"block_id": "b4", "kind": "runbook", "text": RUNBOOK_BLOCK},
]
_DEFAULT: Any = object()


def span_of(fragment: str, text: str = AUDIT_REVIEW_TEXT) -> tuple[int, int]:
    """Half open code point span of the first occurrence of a fragment in the review text."""
    start = text.index(fragment)
    return start, start + len(fragment)


def audit_inputs(
    attempt_id: str = "0" * 31 + "1",
    *,
    scenario_id: str = "checkout-500s",
    final_text: str = AUDIT_FINAL_TEXT,
    review_text: str = AUDIT_REVIEW_TEXT,
    delivered: Any = _DEFAULT,
    keys_version: Any = "k1",
    anonymization_version: str = text_rules.ANONYMIZATION_VERSION,
    key: dict[str, Any] | None = None,
) -> audit.AuditInputs:
    return audit.AuditInputs(
        attempt_id=attempt_id,
        scenario_id=scenario_id,
        final_text=final_text,
        review_text=review_text,
        key=AnswerKey.model_validate(key or key_for(scenario_id)),
        keys_version=keys_version,
        anonymization_version=anonymization_version,
        delivered=AUDIT_DELIVERED if delivered is _DEFAULT else delivered,
    )


def occurrence(
    fragment: str | tuple[int, int],
    kind: str,
    fields: dict[str, Any],
    block_ids: list[str],
    resolution: str = "resolved",
    **extra: Any,
) -> dict[str, Any]:
    start, end = span_of(fragment) if isinstance(fragment, str) else fragment
    return {
        **extra,
        "start": start,
        "end": end,
        "kind": kind,
        "fields": fields,
        "block_ids": block_ids,
        "resolution": resolution,
    }


def original_occurrences() -> list[dict[str, Any]]:
    """The automatic inventory the synthetic extraction found: a log entry, a metric and a deploy."""
    return [
        occurrence("10:02:11", "log", {"timestamp": "10:02:11", "message": None}, ["b1"], "resolved_weak", occ_id="e0"),
        occurrence("handshake_errors", "metric", {"metric": "handshake_errors"}, ["b2"], "resolved_weak", occ_id="e1"),
        occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, ["b3"], occ_id="e2"),
    ]


def _record_id(seq: int) -> str:
    return f"{0xA0000 + seq:032x}"


def make_extraction(
    inputs: audit.AuditInputs, occurrences: list[dict[str, Any]] | None = None, *, seq: int = 1, **overrides: Any
) -> dict[str, Any]:
    record = {
        "record_type": "extraction",
        "record_id": _record_id(seq),
        "seq": seq,
        "attempt_id": inputs.attempt_id,
        "protocol_version": audit.AUDIT_PROTOCOL_VERSION,
        "binding": audit.expected_input_binding(inputs),
        "created_at": "2026-12-23T09:00:00+00:00",
        "extractor_version": "scorer-2",
        "occurrences": original_occurrences() if occurrences is None else occurrences,
    }
    record.update(overrides)
    return record


def make_correction(
    inputs: audit.AuditInputs,
    action: str,
    *,
    ruling: str,
    targets: list[str],
    replacements: list[dict[str, Any]],
    seq: int,
    **overrides: Any,
) -> dict[str, Any]:
    record = {
        "record_type": "correction",
        "record_id": _record_id(seq),
        "seq": seq,
        "attempt_id": inputs.attempt_id,
        "protocol_version": audit.AUDIT_PROTOCOL_VERSION,
        "binding": audit.expected_input_binding(inputs),
        "method_version": audit.AUDIT_METHOD_VERSION,
        "action": action,
        "ruling": ruling,
        "targets": targets,
        "replacements": replacements,
        "reason": "read the whole text against what was delivered",
        "reviewer": "auditor-1",
        "timestamp": "2026-12-23T10:00:00+00:00",
    }
    record.update(overrides)
    return record


def make_signoff(
    inputs: audit.AuditInputs, records: list[dict[str, Any]], *, seq: int, **overrides: Any
) -> dict[str, Any]:
    """A sign-off bound to the ledger exactly as `records` leaves it."""
    binding = audit.signoff_binding(records, inputs)
    assert binding is not None, "the ledger needs an extraction before it can be signed"
    record = {
        "record_type": "signoff",
        "record_id": _record_id(seq),
        "seq": seq,
        "attempt_id": inputs.attempt_id,
        "protocol_version": audit.AUDIT_PROTOCOL_VERSION,
        "binding": binding,
        "method_version": audit.AUDIT_METHOD_VERSION,
        "audit_complete": True,
        "reviewer": "auditor-1",
        "timestamp": "2026-12-23T11:00:00+00:00",
    }
    record.update(overrides)
    return record
