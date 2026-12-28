"""Reads sweep records and scores each attempt (docs/benchmark-method.md).

Offline and evaluator-only: no database, no HTTP, no model, nothing imported from the runtime. Records are
raw inputs and are never changed. Every attempt in them stays an attempt of its own: a failed or incomplete
one, and a rerun that names it, are each scored and reported, and nothing picks a best result.

Errors are fixed sentences made of counts, file numbers, scenario ids and attempt ids. They never repeat text
from a record or an answer key.
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evaluation.records import VERSION_TAG, RecordError, all_configured_as, parse_records

from evaluator import score_audit as audit
from evaluator import score_citations as cites
from evaluator import score_review as review
from evaluator import score_text as text_rules
from evaluator.schemas import AnswerKey

SCORER_VERSION = "11"
METHOD_DOC = Path(__file__).resolve().parent.parent.parent / "docs" / "benchmark-method.md"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
LIMIT_KINDS = {"budget_exhausted", "iteration_limit"}


class ScoreError(Exception):
    """The records cannot be scored. The message never contains record or key text."""


# ---------------------------------------------------------------------------
# Loading and validating the records
# ---------------------------------------------------------------------------


@dataclass
class Attempt:
    attempt_id: str
    scenario_id: str
    repeat: int
    sweep_id: str
    file_number: int
    started: dict[str, Any]
    finished: dict[str, Any] | None
    rerun_of: dict[str, str] | None

    @property
    def status(self) -> str:
        return self.finished["status"] if self.finished else "no_finish_record"


@dataclass
class Loaded:
    files: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, default=str, allow_nan=False).encode()


def _fail(message: str) -> ScoreError:
    return ScoreError(message)


def load_sweeps(paths: list[Path], manifest: dict[str, Any]) -> Loaded:
    """Structure, identities, links and versions of every records file. Raises ScoreError for a file that cannot
    be trusted; incomplete sweeps and attempts are not errors, they are kept and reported."""
    splits = {e["id"]: e for e in manifest["scenarios"]}
    loaded = Loaded()
    seen_sweeps: set[str] = set()
    by_id: dict[str, Attempt] = {}
    for number, path in enumerate(paths, start=1):
        # Read once: the published hash is of the very bytes that were parsed and scored.
        data: bytes | None = None
        records: list[dict[str, Any]] | None = None
        try:
            data = path.read_bytes()
            records = parse_records(data)
        except (OSError, RecordError):
            pass
        if data is None or records is None:
            raise _fail(f"records file {number}: unreadable or corrupt")
        file_info = _check_file(number, path, records, manifest, seen_sweeps, splits)
        file_info["sha256"], file_info["bytes"] = digest(data), len(data)
        # Records made under different settings are not comparable, so they are never totalled together (D-10).
        if not all_configured_as(records, loaded.files[0]["config"] if loaded.files else file_info["config"]):
            raise _fail(f"records file {number}: a sweep or attempt has a missing or different configuration")
        loaded.files.append(file_info)
        started: dict[str, dict[str, Any]] = {}
        finished: dict[str, dict[str, Any]] = {}
        for record in records:
            kind = record["type"]
            if kind == "attempt_started":
                aid = _attempt_id(record, number)
                if aid in started or aid in by_id:
                    raise _fail(f"records file {number}: attempt {aid} appears more than once")
                _check_started(record, splits, number)
                started[aid] = record
            elif kind == "attempt_finished":
                aid = _attempt_id(record, number)
                if aid not in started:
                    raise _fail(f"records file {number}: attempt {aid} has a finish record but no start record")
                if aid in finished:
                    raise _fail(f"records file {number}: attempt {aid} finished more than once")
                if "status" not in record or not isinstance(record["status"], str):
                    raise _fail(f"records file {number}: attempt {aid} has no status")
                _check_scenario(number, record.get("scenario_id"), splits)
                if (record.get("scenario_id"), record.get("repeat")) != (
                    started[aid]["scenario_id"],
                    started[aid]["repeat"],
                ):
                    raise _fail(f"records file {number}: attempt {aid} finished as a different scenario or repeat")
                finished[aid] = record
        for aid, start in started.items():
            attempt = Attempt(
                aid,
                start["scenario_id"],
                start["repeat"],
                file_info["sweep_id"],
                number,
                start,
                finished.get(aid),
                start.get("rerun_of"),
            )
            by_id[aid] = attempt
            loaded.attempts.append(attempt)
            if aid not in finished:
                loaded.findings.append({"code": "attempt_incomplete", "attempt_id": aid, "file": number})
            else:
                inv = finished[aid].get("investigation")
                _, status, note = retry_accounting(inv if isinstance(inv, dict) else None)
                if status != "established":
                    loaded.findings.append(
                        {"code": f"retry_provenance_{status}", "attempt_id": aid, "file": number, "problem": note}
                    )
        plan = file_info.get("plan") or []
        have = {(a.scenario_id, a.repeat) for a in loaded.attempts if a.file_number == number}
        for item in plan:
            if (item["scenario_id"], item["repeat"]) not in have:
                loaded.findings.append(
                    {
                        "code": "planned_not_started",
                        "scenario_id": item["scenario_id"],
                        "repeat": item["repeat"],
                        "file": number,
                    }
                )
        if not file_info["finished"]:
            loaded.findings.append({"code": "sweep_not_finished", "file": number})
    _check_links(loaded, by_id)
    return loaded


def _attempt_id(record: dict[str, Any], number: int) -> str:
    aid = record.get("attempt_id")
    if not isinstance(aid, str) or not HEX32.match(aid):
        raise _fail(f"records file {number}: an attempt id is missing or malformed")
    return aid


def _check_file(
    number: int,
    path: Path,
    records: list[dict[str, Any]],
    manifest: dict[str, Any],
    seen: set[str],
    splits: dict[str, Any],
) -> dict[str, Any]:
    if not records:
        raise _fail(f"records file {number}: no records")
    sweep_ids = {r.get("sweep_id") for r in records}
    if len(sweep_ids) != 1 or not isinstance(next(iter(sweep_ids)), str):
        raise _fail(f"records file {number}: records do not belong to exactly one sweep")
    sweep_id = next(iter(sweep_ids))
    if path.name != f"sweep-{sweep_id}.jsonl":
        raise _fail(f"records file {number}: the file name does not match its sweep id")
    if sweep_id in seen:
        raise _fail(f"records file {number}: the same sweep was supplied twice")
    seen.add(sweep_id)
    for index, record in enumerate(records, start=1):
        if record.get("seq") != index or not isinstance(record.get("type"), str):
            raise _fail(f"records file {number}: the sequence is broken at record {index}")
    first = records[0]
    if first["type"] != "sweep_started":
        raise _fail(f"records file {number}: the first record is not the sweep start")
    if first.get("manifest_version") != manifest["manifest_version"]:
        raise _fail(f"records file {number}: manifest version does not match the repository manifest")
    plan = first.get("plan")
    if not isinstance(plan, list) or not all(
        isinstance(p, dict) and isinstance(p.get("scenario_id"), str) and isinstance(p.get("repeat"), int) for p in plan
    ):
        raise _fail(f"records file {number}: the sweep plan is malformed")
    for item in plan:
        _check_scenario(number, item["scenario_id"], splits)
    for record in records:
        if record["type"] == "sweep_finished":
            for item in record.get("results") or []:
                _check_scenario(number, item.get("scenario_id") if isinstance(item, dict) else None, splits)
    return {
        "number": number,
        "sweep_id": sweep_id,
        "manifest_version": first["manifest_version"],
        "plan": plan,
        "config": first.get("config"),
        "finished": any(r["type"] == "sweep_finished" for r in records),
        "stopped": next((r.get("stopped") for r in records if r["type"] == "sweep_finished"), None),
        "records": len(records),
    }


def _check_scenario(number: int, scenario: Any, splits: dict[str, Any]) -> None:
    entry = splits.get(scenario) if isinstance(scenario, str) else None
    if entry is None:
        raise _fail(f"records file {number}: a record names a scenario that is not in the manifest")
    if entry["split"] != "development":
        raise _fail(f"records file {number}: a record names a held-back scenario (phase 1 scores development only)")


def _check_started(record: dict[str, Any], splits: dict[str, Any], number: int) -> None:
    scenario = record.get("scenario_id")
    entry = splits.get(scenario) if isinstance(scenario, str) else None
    if entry is None:
        raise _fail(f"records file {number}: an attempt names a scenario that is not in the manifest")
    if entry["split"] != "development" or record.get("split") != "development":
        raise _fail(
            f"records file {number}: an attempt is not a development scenario (phase 1 scores development only)"
        )
    expected_kind = "generator" if entry["origin"] == "existing" else "fixture"
    if record.get("kind") != expected_kind:
        raise _fail(f"records file {number}: scenario {scenario} has a kind that disagrees with the manifest")
    if not isinstance(record.get("repeat"), int) or record["repeat"] < 1:
        raise _fail(f"records file {number}: scenario {scenario} has a malformed repeat")
    link = record.get("rerun_of")
    if link is not None and not (
        isinstance(link, dict) and isinstance(link.get("sweep_id"), str) and isinstance(link.get("attempt_id"), str)
    ):
        raise _fail(f"records file {number}: scenario {scenario} has a malformed rerun link")


def _check_links(loaded: Loaded, by_id: dict[str, Attempt]) -> None:
    for attempt in loaded.attempts:
        link = attempt.rerun_of
        if not link:
            continue
        target = by_id.get(link["attempt_id"])
        if target is None:
            loaded.findings.append({"code": "rerun_target_not_supplied", "attempt_id": attempt.attempt_id})
            continue
        if target.sweep_id != link["sweep_id"]:
            raise _fail(f"attempt {attempt.attempt_id}: its rerun link names the wrong sweep")
        if target.scenario_id != attempt.scenario_id:
            raise _fail(f"attempt {attempt.attempt_id}: its rerun link points at a different scenario")
        if target.status == "completed":
            loaded.findings.append({"code": "rerun_of_completed_attempt", "attempt_id": attempt.attempt_id})
        if target.attempt_id == attempt.attempt_id:
            raise _fail(f"attempt {attempt.attempt_id}: it is a rerun of itself")


# ---------------------------------------------------------------------------
# Review decisions
# ---------------------------------------------------------------------------

CITATION_RULINGS = {"resolved", "unresolved", "cannot_decide"}
REF_ITEM = re.compile(r"^(?:log|metric|deploy|runbook|unclassified)-[0-9a-f]{10}$")


def ruling_allowed(kind: str, item: str, ruling: str) -> bool:
    """Whether a per-item decision makes sense. Only citation decisions are per item. Cause grading is a
    whole-hypothesis ruling (score_review.py), so a per-item cause decision is refused rather than ignored."""
    return kind == "citation" and bool(REF_ITEM.match(item)) and ruling in CITATION_RULINGS


def load_decisions(path: Path | None) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
    """The latest decision for each (attempt, item), and every decision in order. Append-only on disk."""
    if path is None:
        return {}, []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raw = None
    if raw is None:
        raise _fail("the decisions file is unreadable")
    history: list[dict[str, Any]] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        item: Any = None
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            pass
        ok = isinstance(item, dict) and all(
            isinstance(item.get(k), str) and item[k]
            for k in ("decision_id", "attempt_id", "item", "ruling", "reason", "kind")
        )
        if not ok or not HEX32.match(item["attempt_id"]):
            raise _fail(f"the decisions file is malformed at line {number}")
        if not ruling_allowed(item["kind"], item["item"], item["ruling"]):
            raise _fail(f"the decisions file has a ruling that is not allowed at line {number}")
        history.append(item)
    ids = [d["decision_id"] for d in history]
    if len(set(ids)) != len(ids):
        raise _fail("the decisions file repeats a decision id")
    current: dict[tuple[str, str], dict[str, Any]] = {}
    for decision in history:
        current[(decision["attempt_id"], decision["item"])] = decision
    return current, history


# ---------------------------------------------------------------------------
# Scoring one attempt
# ---------------------------------------------------------------------------


@dataclass
class Context:
    keys: dict[str, AnswerKey]
    keyset: Any
    decisions: dict[tuple[str, str], dict[str, Any]]
    prices: dict[str, Any] | None
    foreign: dict[str, list[cites.Block]]  # attempt id -> blocks it was delivered
    # attempt id -> its latest whole-hypothesis ruling, exactly as filed (it is validated when graded)
    rulings: dict[str, dict[str, Any]] = field(default_factory=dict)
    # attempt id -> its citation audit ledger records, in file order. No ledger means every audit is pending.
    ledger: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _parse_raw(text: str) -> tuple[str, str]:
    """The summary and reasoning in a raw final response. Written to match the runtime's own parsing without
    importing it."""
    summary = reasoning = ""
    m = re.search(r"HYPOTHESIS:\s*\n(.*?)(?=\nCONFIDENCE:)", text, re.DOTALL | re.IGNORECASE)
    if m:
        summary = m.group(1).strip()
    m = re.search(r"REASONING:\s*\n?(.*)", text, re.DOTALL | re.IGNORECASE)
    if m:
        reasoning = m.group(1).strip()
    if not summary and text.strip():
        summary = text.strip()
    return summary, reasoning


def confidence_state(final_text: Any, hypothesis: dict[str, Any] | None, recorded_flag: Any) -> dict[str, Any]:
    if hypothesis is None and not (isinstance(final_text, str) and final_text.strip()):
        return {"state": "not-applicable", "value": None}
    if not isinstance(final_text, str):
        return {"state": "unavailable", "value": None, "note": "the raw model output was not captured"}
    values = sorted({m.lower() for m in re.findall(r"CONFIDENCE:\s*(low|medium|high)", final_text, re.IGNORECASE)})
    if len(values) == 1:
        result = {"state": "stated", "value": values[0]}
    elif not values:
        result = {"state": "missing", "value": None}
    else:
        result = {"state": "ambiguous", "value": None, "note": "the raw output states more than one confidence"}
    if isinstance(recorded_flag, bool) and recorded_flag != (result["state"] in ("stated", "ambiguous")):
        result["note"] = "the harness's own confidence_stated flag disagrees with the raw output"
    return result


def _decision(ctx: Context, attempt_id: str, item: str) -> dict[str, Any] | None:
    return ctx.decisions.get((attempt_id, item))


def grade_causes(attempt_id: str, text: str, key: AnswerKey, ctx: Context, *, usable: bool) -> dict[str, Any]:
    """The cause grade for one attempt (docs/decision-log.md D-1).

    The grade of record comes from a complete, current whole-hypothesis ruling and from nothing else. The
    wording rules below only produce a provisional annotation, kept beside it. A run that finished with an
    answer and has no accepted ruling has no grade: it is `needs-review`. A run that failed, timed out or gave
    no answer is `incorrect` whatever a ruling says; its text, if any, is still reviewed for forbidden causes."""
    provisional = _provisional_reading(text, key)
    labelled = review.forbidden_items(key)
    items = [item for item, _ in labelled]
    has_text = bool(text.strip())
    binding = review.expected_binding(
        attempt_id,
        text,
        key,
        keys_version=getattr(ctx.keyset, "keys_version", None),
        anonymization_version=text_rules.ANONYMIZATION_VERSION,
    )
    status, problems, stale = "not_required", [], []
    record: dict[str, Any] | None = None
    ruling_id = None
    if has_text:
        ruling = ctx.rulings.get(attempt_id)
        if ruling is None:
            status = "pending"
        else:
            check = review.check_ruling(ruling, items, binding)
            status, problems, stale = check.status, check.problems, check.stale
            ruling_id = ruling.get("ruling_id") if isinstance(ruling, dict) else None
            if status == "ruled":
                record = review.readings_from_ruling(ruling, labelled)

    true_asserted = record["true_cause_asserted"] if record else False
    forbidden_asserted = list(record["forbidden_asserted"]) if record else []
    area_named = record["area_named"] if record else None
    if not usable:
        grade = "incorrect"
    elif record is None:
        grade = "needs-review"
    elif forbidden_asserted:
        grade = "incorrect"
    elif true_asserted:
        grade = "correct"
    else:
        grade = "partial" if area_named else "incorrect"
    awaiting = status in ("pending", "rejected_incomplete", "rejected_stale")
    return {
        "grade": grade,
        "grade_of_record": grade if (record is not None or not usable) else None,
        "true_cause_asserted": true_asserted if record else None,
        "forbidden_asserted": forbidden_asserted,
        "area_named": area_named,
        "open_review_items": ["whole_hypothesis"] if awaiting else [],
        "review": {
            "status": status,
            "problems": problems,
            "stale_fields": stale,
            "ruling_id": ruling_id,
            "binding": binding,
            "protocol_version": review.REVIEW_PROTOCOL_VERSION,
        },
        "provisional": provisional,
    }


def _provisional_reading(text: str, key: AnswerKey) -> dict[str, Any]:
    """The wording rules' reading of the text. It is an annotation for ordering the review queue and for
    counting how often it disagrees with the ruling. It is never a grade."""
    all_phrases = (
        list(key.true_cause.match)
        + [p for c in key.forbidden_causes for p in c.match]
        + list(key.unrelated_deploy_phrases)
    )
    true_reading = text_rules.read_cause(text, key.true_cause.match, all_phrases)
    forbidden = [(c.label, text_rules.read_cause(text, c.match, all_phrases)) for c in key.forbidden_causes]
    if key.unrelated_deploy_phrases:
        forbidden.append(("unrelated deploy", text_rules.read_cause(text, key.unrelated_deploy_phrases, all_phrases)))
    unmatched = text_rules.unmatched_causal_claims(text, all_phrases)
    attention: list[str] = []
    notes: list[dict[str, Any]] = []

    def counts_as_asserted(item: str, reading: text_rules.CauseReading, *, forbidden_cause: bool) -> bool:
        if reading.asserted:
            if any(c.state == "quoted" for c in reading.candidates):
                attention.append(item)
            return True
        if not reading.pending:
            return False
        attention.append(item)
        return forbidden_cause  # undecided: the conservative reading (section 3)

    true_asserted = counts_as_asserted("true_cause", true_reading, forbidden_cause=False)
    forbidden_asserted: list[str] = []
    definite: list[str] = []
    for index, (label, reading) in enumerate(forbidden):
        if counts_as_asserted(f"forbidden:{index}", reading, forbidden_cause=True):
            forbidden_asserted.append(label)
        if reading.asserted:
            definite.append(label)
        for c in reading.candidates:
            notes.append({"cause": f"forbidden:{index}", "state": c.state, "sentence": c.sentence, "reason": c.reason})
    for c in true_reading.candidates:
        notes.append({"cause": "true_cause", "state": c.state, "sentence": c.sentence, "reason": c.reason})
    if unmatched:
        attention.append("semantic")
    area = text_rules.has_phrase(text, list(key.area_terms))
    if forbidden_asserted:
        grade = "incorrect"
    elif true_asserted:
        grade = "correct"
    else:
        grade = "partial" if area else "incorrect"
    return {
        "label": "provisional",
        "grade": grade,
        "true_cause_asserted": true_asserted,
        "forbidden_asserted": forbidden_asserted,
        "forbidden_asserted_without_review": definite,
        "area_named": area,
        "attention_items": attention,
        "readings": notes,
        "unmatched_causal_claims": unmatched,
    }


def _has_cache_tokens(raw: Any) -> bool:
    if isinstance(raw, dict):
        return any(
            ("cache" in str(k).lower() and isinstance(v, int | float) and not isinstance(v, bool) and v > 0)
            or _has_cache_tokens(v)
            for k, v in raw.items()
        )
    return False


RETRY_PROVENANCE_VERSION = 1
# Schedulers whose retry classifications are understood, and whether they can ever retry. `fail_stop_loop` is
# what Mode A runs. `scheduler_links` is the form a retrying scheduler must record; nothing emits it yet.
RETRY_SCHEDULERS = {("fail_stop_loop", 1): False, ("scheduler_links", 1): True}
# Client configurations shown not to repeat a request: provider, SDK and pinned version.
NO_HIDDEN_RETRY_CLIENTS = {("anthropic", "anthropic", "2.23.0"), ("gemini", "google-genai", "2.29.0")}
_RETRY_TARGET_OUTCOMES = ("api_error", "unusable")


def retry_accounting(inv: dict[str, Any] | None) -> tuple[int | None, str, str]:
    """(retries, status, note) for one investigation. Retries are a number only when every invocation's
    provenance checks out; otherwise None, never zero. Status is `established`, `absent`, `incomplete`,
    `unsupported`, `unknown` or `invalid`. The note is a fixed sentence with nothing from the record in it."""
    block = (inv or {}).get("retry_provenance")
    if block is None:
        return None, "absent", "the record carries no retry provenance, so retries are not inferred"
    if not isinstance(block, dict):
        return None, "invalid", "the retry provenance is not an object"
    version = block.get("version")
    if type(version) is not int or version != RETRY_PROVENANCE_VERSION:
        return None, "unsupported", "the retry provenance version is not supported"
    if block.get("coverage") != "complete":
        return None, "incomplete", "retry provenance does not cover every invocation"
    calls = (inv or {}).get("model_calls")
    if not isinstance(calls, list) or not calls or not all(isinstance(c, dict) for c in calls):
        return None, "invalid", "coverage is claimed without a list of invocations"

    earlier: dict[str, tuple[Any, Any]] = {}  # invocation id -> (counted, outcome)
    schedulers: set[tuple[str, int]] = set()
    retries, unestablished, failed = 0, None, False
    last_number = 0
    for call in calls:
        prov = call.get("provenance")
        if not isinstance(prov, dict):
            return None, "invalid", "an invocation has no provenance"
        number, counted, outcome = call.get("attempt_no"), call.get("counted"), call.get("outcome")
        if type(number) is not int or number <= last_number or type(counted) is not bool:
            return None, "invalid", "an invocation is out of order or does not say whether it was sent"
        last_number = number
        identity, retry = prov.get("invocation_id"), prov.get("retry")
        if not isinstance(identity, str) or not HEX32.match(identity) or identity in earlier:
            return None, "invalid", "an invocation identity is missing, malformed or repeated"
        name, scheduler_version = prov.get("scheduler"), prov.get("scheduler_version")
        if not isinstance(name, str) or type(scheduler_version) is not int:
            return None, "invalid", "an invocation does not name its scheduler"
        if (name, scheduler_version) not in RETRY_SCHEDULERS:
            return None, "unsupported", "the scheduler is not one whose retry classification is understood"
        schedulers.add((name, scheduler_version))
        if not isinstance(retry, dict) or set(retry) != {"classification", "of"}:
            return None, "invalid", "a retry classification is missing or malformed"
        kind, target = retry["classification"], retry["of"]
        if kind == "retry":
            if not RETRY_SCHEDULERS[(name, scheduler_version)]:
                return None, "invalid", "a scheduler that never retries recorded a retry"
            if not counted:
                return None, "invalid", "a call that was not sent is recorded as a retry"
            found = earlier.get(target) if isinstance(target, str) else None
            if found is None or found[0] is not True or found[1] not in _RETRY_TARGET_OUTCOMES:
                return None, "invalid", "a retry does not link to an earlier sent failure of this investigation"
            retries += 1
        elif kind not in ("not_retry", "unknown") or target is not None:
            return None, "invalid", "a retry classification is missing or malformed"
        elif kind == "unknown":
            unestablished = ("unknown", "a scheduler did not know whether a call was a retry")
        if counted:
            if failed and not RETRY_SCHEDULERS[(name, scheduler_version)]:
                return None, "invalid", "a call was sent after a failure in a loop that stops at failures"
            client = prov.get("client")
            if not isinstance(client, dict):
                unestablished = ("unsupported", "a sent call has no evidence of its client's retry setting")
            else:
                setting = (client.get("provider"), client.get("sdk"), client.get("sdk_version"))
                supported = all(isinstance(v, str) for v in setting) and setting in NO_HIDDEN_RETRY_CLIENTS
                if not supported or type(client.get("max_retries")) is not int or client["max_retries"] != 0:
                    unestablished = ("unsupported", "a sent call's client is not shown to have retries off")
        failed = failed or outcome in (*_RETRY_TARGET_OUTCOMES, "preflight_error")
        earlier[identity] = (counted, outcome)
    if len(schedulers) > 1:
        return None, "invalid", "one investigation names more than one scheduler"
    if unestablished:
        return None, unestablished[0], unestablished[1]
    return retries, "established", "every invocation is classified and every sent call had SDK retries off"


def _usage(inv: dict[str, Any] | None) -> dict[str, Any]:
    calls = (inv or {}).get("model_calls")
    if not isinstance(calls, list):
        return {"available": False}
    counted = [c for c in calls if c.get("counted") is True]
    per_call, missing, lower = [], [], []
    prompts: list[int] = []
    completions: list[int] = []
    models = set()
    for call in calls:
        usage = call.get("usage") if isinstance(call.get("usage"), dict) else None
        p = usage.get("prompt_tokens") if usage else None
        c = usage.get("completion_tokens") if usage else None
        per_call.append(
            {
                "attempt_no": call.get("attempt_no"),
                "counted": call.get("counted"),
                "outcome": call.get("outcome"),
                "elapsed_ms": call.get("elapsed_ms"),
                "prompt_tokens": p if isinstance(p, int) else None,
                "completion_tokens": c if isinstance(c, int) else None,
                "usage_lower_bound": bool(usage and usage.get("usage_lower_bound")),
                "cache_tokens": _has_cache_tokens(usage.get("usage_raw") if usage else None),
                "model": usage.get("model") if usage else None,
            }
        )
        if call.get("counted") is True:
            if isinstance(p, int):
                prompts.append(p)
            if isinstance(c, int):
                completions.append(c)
            if usage is None or not isinstance(p, int) or not isinstance(c, int):
                missing.append(call.get("attempt_no"))
            elif usage.get("usage_lower_bound"):
                lower.append(call.get("attempt_no"))
            if usage and usage.get("model"):
                models.add(usage["model"])
    complete = bool(counted) and not missing and not lower
    errors = (inv or {}).get("errors") or []
    return {
        "available": True,
        # Only calls that were really sent count; refused and preflight-failed attempts are listed, not counted.
        "model_calls": len(counted),
        "counted_model_calls": len(counted),
        "attempt_records": len(calls),
        "uncounted_model_calls": len(calls) - len(counted),
        "calls": per_call,
        # None when calls were sent and none of them reported the count: unknown, not zero.
        "prompt_tokens_known": sum(prompts) if prompts or not counted else None,
        "completion_tokens_known": sum(completions) if completions or not counted else None,
        "tokens_complete": complete,
        "tokens_are_lower_bounds": not complete,
        "calls_without_usage": missing,
        "calls_with_lower_bound_usage": lower,
        "models": sorted(models),
        **dict(zip(("retries", "retry_provenance", "retries_note"), retry_accounting(inv), strict=True)),
        "revisions": None,
        "tool_calls": len((inv or {}).get("tool_calls") or []),
        "limit_hit": any(isinstance(e, dict) and e.get("kind") in LIMIT_KINDS for e in errors)
        or any(c.get("outcome") == "budget_exhausted" for c in calls),
        "recorded_totals": (inv or {}).get("usage_totals"),
    }


def _cost(usage: dict[str, Any], prices: dict[str, Any] | None) -> dict[str, Any]:
    if prices is None:
        return {"cost": None, "cost_lower_bound": None, "reason": "no price table was supplied"}
    if not usage.get("available"):
        return {"cost": None, "cost_lower_bound": None, "reason": "no model calls were recorded"}
    total, known_total, unknown = 0.0, True, []
    for call in usage["calls"]:
        if call["counted"] is not True:
            continue
        price = prices["models"].get(call["model"]) if call["model"] else None
        p, c = call["prompt_tokens"], call["completion_tokens"]
        if call["cache_tokens"]:
            # The table has no cache rates and the token split is not known, so this call is not priced: no
            # exact cost, and nothing added to the lower bound.
            known_total = False
            unknown.append(call["attempt_no"])
            continue
        if price is None or p is None or c is None or call["usage_lower_bound"]:
            known_total = False
            unknown.append(call["attempt_no"])
            if price is not None:
                total += ((p or 0) * price["input"] + (c or 0) * price["output"]) / 1_000_000
            continue
        total += (p * price["input"] + c * price["output"]) / 1_000_000
    return {
        "cost": round(total, 6) if known_total and usage["counted_model_calls"] else None,
        "cost_lower_bound": round(total, 6),
        "calls_without_cost": unknown,
        "prices_read_on": prices.get("read_on"),
    }


def _latency(finished: dict[str, Any] | None) -> dict[str, Any]:
    sse = (finished or {}).get("sse")
    if not isinstance(sse, dict):
        return {"measured": False, "to_hypothesis_ms": None, "to_completion_ms": None}
    events = [e for e in sse.get("events") or [] if isinstance(e, dict)]
    hypothesis = next((e["t_ms"] for e in events if e.get("type") == "hypothesis"), None)
    terminal = next((e for e in events if e.get("type") in ("done", "error")), None)
    return {
        "measured": True,
        "to_hypothesis_ms": hypothesis,
        "to_completion_ms": terminal["t_ms"] if terminal else sse.get("total_ms"),
        "terminal_event": terminal["type"] if terminal else None,
        "timed_out": bool(sse.get("timed_out")),
        "stream_total_ms": sse.get("total_ms"),
    }


def _provenance(attempt: Attempt, key: AnswerKey, ctx: Context) -> dict[str, Any]:
    setup = (attempt.finished or {}).get("setup")
    record_fixture = setup.get("fixture_version") if isinstance(setup, dict) else None
    if not isinstance(setup, dict):
        fixture = "no_setup_in_record"
    elif record_fixture in (None, ""):
        fixture = "absent_in_record"
    elif record_fixture == key.fixture_version:
        fixture = "match"
    else:
        fixture = "mismatch"
    fixture_id = setup.get("fixture_id") if isinstance(setup, dict) else None
    # Only the value declared at launch counts. Collection writes it nowhere else, so a later record cannot
    # supply or replace it.
    rubric_in_record = attempt.started.get("rubric_version")
    if rubric_in_record in (None, ""):
        rubric = "absent_in_record"
    elif not (isinstance(rubric_in_record, str) and VERSION_TAG.fullmatch(rubric_in_record)):
        rubric = "mismatch"  # collection cannot have declared it, even if the keys hold the same text
    else:
        rubric = "match" if rubric_in_record == key.rubric_version else "mismatch"
    return {
        "fixture_version_check": fixture,
        "fixture_version_in_record": record_fixture,
        "fixture_id_check": "not_applicable"
        if fixture_id in (None, "")
        else ("match" if fixture_id == attempt.scenario_id else "mismatch"),
        "rubric_version_check": rubric,
        "key_version": key.key_version,
        "key_rubric_version": key.rubric_version,
        "key_fixture_version": key.fixture_version,
        "keys_version": ctx.keyset.keys_version,
        "harness_config": attempt.started.get("config"),
    }


def attempt_blocks(attempt: Attempt) -> cites.Delivery:
    inv = (attempt.finished or {}).get("investigation")
    calls = inv.get("model_calls") if isinstance(inv, dict) else None
    return cites.delivered_blocks(calls if isinstance(calls, list) else [])


def score_citations(attempt: Attempt, text: str, ctx: Context) -> dict[str, Any]:
    if not text.strip():
        return {"result": "not-applicable", "note": "no final hypothesis", "refs": [], "unclassified": []}
    delivery = attempt_blocks(attempt)
    refs, unclassified = cites.extract_references(text, delivery.blocks, text_rules.split_sentences(text))
    if not delivery.verifiable:
        return {
            "result": "unavailable",
            "note": "the captured request context of every counted call is needed to show what was delivered",
            "refs": [
                {"ref_id": r.ref_id, "kind": r.kind, "sentence": r.sentence, "status": "unverifiable"} for r in refs
            ],
            "unclassified": [{"ref_id": u.ref_id, "sentence": u.sentence, "reason": u.reason} for u in unclassified],
            "counted_calls": delivery.counted_calls,
            "calls_with_context": delivery.calls_with_context,
        }
    foreign = [b for aid, blocks in ctx.foreign.items() if aid != attempt.attempt_id for b in blocks]
    inv = (attempt.finished or {}).get("investigation") or {}
    stored = json.dumps([t.get("output") for t in inv.get("tool_calls") or []], default=str)
    rows, resolved, weak, unresolved, ambiguous = [], 0, 0, 0, 0
    for ref in refs:
        res = cites.resolve(ref, delivery.blocks)
        status, reason = res.status, None
        decision = _decision(ctx, attempt.attempt_id, ref.ref_id)
        if res.status == "ambiguous":
            if decision and decision["ruling"] == "resolved":
                status = "resolved-reviewed"
            elif decision and decision["ruling"] == "unresolved":
                status = "unresolved-reviewed"
            else:
                status = "unresolved-ambiguous"
        elif res.status == "unresolved":
            reason = cites.explain_unresolved(ref, foreign, stored)
        if status in ("resolved", "resolved-weak", "resolved-reviewed"):
            resolved += 1
            weak += status == "resolved-weak"
        else:
            unresolved += 1
            ambiguous += status == "unresolved-ambiguous"
        rows.append(
            {
                "ref_id": ref.ref_id,
                "kind": ref.kind,
                "text": ref.text,
                "sentence": ref.sentence,
                "status": status,
                "blocks": res.blocks,
                "note": res.note,
                "reason": reason,
                "needs_review": res.status == "ambiguous" and decision is None,
            }
        )
    pending = []
    unclassified_rows = []
    for item in unclassified:
        decision = _decision(ctx, attempt.attempt_id, item.ref_id)
        state = "pending"
        if decision and decision["ruling"] == "resolved":
            resolved += 1
            state = "resolved-reviewed"
        elif decision and decision["ruling"] == "unresolved":
            unresolved += 1
            state = "unresolved-reviewed"
        elif decision:
            state = "cannot_decide"
            unresolved += 1
        else:
            pending.append(item.ref_id)
        unclassified_rows.append(
            {"ref_id": item.ref_id, "sentence": item.sentence, "reason": item.reason, "status": state}
        )
    total = len(rows) + sum(1 for u in unclassified_rows if u["status"] != "pending")
    if unresolved:
        result = "fail"
    elif pending:
        result = "needs-review"
    elif total >= 1:
        result = "pass"
    else:
        result = "none"
    return {
        "result": result,
        "refs_total": total,
        "refs_resolved": resolved,
        "refs_unresolved": unresolved,
        "refs_weak": weak,
        "refs_unresolved_ambiguous": ambiguous,
        "refs_pending_review": len(pending),
        "refs": rows,
        "unclassified": unclassified_rows,
        "delivered_blocks": len(delivery.blocks),
    }


# ---------------------------------------------------------------------------
# Audited citations (docs/decision-log.md D-3)
# ---------------------------------------------------------------------------

CITATION_COUNTS = ("refs_total", "refs_resolved", "refs_unresolved", "refs_weak", "refs_unresolved_ambiguous")
# Where an attempt with hypothesis text can stand. Only `complete` yields a result.
AUDIT_STATUSES = ("complete", "pending", "rejected_incomplete", "rejected_stale", "unavailable_context")


def audit_inputs(
    attempt: Attempt, text: str, delivery: cites.Delivery, key: AnswerKey, keys_version: str
) -> audit.AuditInputs:
    """What an attempt's citation audit is bound to, rebuilt from the records and the frozen key. The audit
    packets and the scorer both use this, so the scorer never has to believe what a packet file says."""
    return audit.AuditInputs(
        attempt_id=attempt.attempt_id,
        scenario_id=attempt.scenario_id,
        final_text=text,
        review_text=text_rules.anonymize(text)[0],
        key=key,
        keys_version=keys_version,
        anonymization_version=text_rules.ANONYMIZATION_VERSION,
        delivered=[b.view() for b in delivery.blocks] if delivery.verifiable else None,
    )


def audited_citations(attempt: Attempt, text: str, key: AnswerKey, ctx: Context) -> dict[str, Any]:
    """The citation result of record. It comes from a complete, current ledger audit or it is None: the automatic
    reading, a per-reference decision and an earlier sign-off are never used in its place."""
    empty: dict[str, Any] = {"result": None, **dict.fromkeys(CITATION_COUNTS), "references": None}
    if not text.strip():
        return {**empty, "result": "not-applicable", "audit": {"status": "not_applicable"}}
    inputs = audit_inputs(attempt, text, attempt_blocks(attempt), key, ctx.keyset.keys_version)
    state = audit.check_audit(ctx.ledger.get(attempt.attempt_id, []), inputs)
    info: dict[str, Any] = {
        # Missing context blocks the result even when the ledger itself has been signed.
        "status": state.status if inputs.context_available else "unavailable_context",
        "ledger_status": state.status,
        "problems": state.problems,
        "stale_fields": state.stale_fields,
        "ledger_revision": state.ledger_revision,
    }
    if info["status"] != "complete":
        return {**empty, "audit": info}
    assert state.distinct is not None and state.corrected_inventory_sha256 is not None
    assert state.ledger_revision is not None
    info["signoff_id"] = state.signoff_id
    info["corrected_inventory_sha256"] = state.corrected_inventory_sha256
    info["binding"] = audit.expected_signoff_binding(inputs, state.corrected_inventory_sha256, state.ledger_revision)
    found = _counts(r["resolution"] for r in state.distinct)
    total = len(state.distinct)
    weak, ambiguous = found.get("resolved_weak", 0), found.get("unresolved_ambiguous", 0)
    resolved = found.get("resolved", 0) + weak
    unresolved = total - resolved
    return {
        "result": "fail" if unresolved else "pass" if total else "none",
        "refs_total": total,
        "refs_resolved": resolved,
        "refs_unresolved": unresolved,
        "refs_weak": weak,
        "refs_unresolved_ambiguous": ambiguous,
        "references": state.distinct,
        "audit": info,
    }


def citations_complete(rows: list[dict[str, Any]]) -> bool:
    """Every attempt that needs a citation audit has a complete, current one."""
    return all(r["citations"]["audit"]["status"] in ("complete", "not_applicable") for r in rows)


def score_attempt(attempt: Attempt, ctx: Context) -> dict[str, Any]:
    key = ctx.keys[attempt.scenario_id]
    finished = attempt.finished
    inv = finished.get("investigation") if finished and isinstance(finished.get("investigation"), dict) else None
    hypotheses = inv.get("hypotheses") if inv else None
    hypothesis = hypotheses[-1] if isinstance(hypotheses, list) and hypotheses else None
    summary = (hypothesis or {}).get("summary") or ""
    reasoning = (hypothesis or {}).get("reasoning") or ""
    text = f"{summary}\n{reasoning}".strip()
    raw = inv.get("final_text") if inv else None
    completed = attempt.status == "completed"
    usable = completed and bool(text)
    raw_mismatch = False
    if isinstance(raw, str) and raw.strip() and hypothesis is not None:
        raw_mismatch = _parse_raw(raw) != (summary, reasoning)
    confidence = confidence_state(raw, hypothesis, inv.get("confidence_stated") if inv else None)
    causes = grade_causes(attempt.attempt_id, text, key, ctx, usable=usable)
    provisional = (
        score_citations(attempt, text, ctx)
        if (hypothesis is not None or text)
        else {"result": "not-applicable", "refs": [], "unclassified": []}
    )
    citations = {**audited_citations(attempt, text, key, ctx), "provisional": provisional}
    usage = _usage(inv)
    prov = _provenance(attempt, key, ctx)
    grade = causes["grade"]
    checks = (prov["fixture_version_check"], prov["rubric_version_check"], prov["fixture_id_check"])
    verified = checks[0] == "match" and checks[1] == "match" and checks[2] in ("match", "not_applicable")
    mismatch = "mismatch" in checks
    comparison = "verified" if verified else "provenance_mismatch" if mismatch else "unverified_provenance"
    flags = []
    if not completed:
        flags.append("failed_or_incomplete")
    if causes["forbidden_asserted"]:
        flags.append("forbidden_cause_assertion")
    audit_status = citations["audit"]["status"]
    if citations["result"] == "fail":
        flags.append("citation_failure")
    if audit_status == "pending":
        flags.append("citation_audit_pending")
    if audit_status in ("rejected_incomplete", "rejected_stale"):
        flags.append("citation_audit_rejected")
    if audit_status == "unavailable_context":
        flags.append("citation_context_unavailable")
    # The automatic reading is only worth a flag until an audit replaces it, and the flag says what it is.
    unaudited = audit_status != "complete"
    if unaudited and (provisional["result"] in ("fail", "unavailable") or provisional.get("refs_unresolved")):
        flags.append("provisional_citation_concern")
    if (
        confidence["state"] == "stated"
        and confidence["value"] == "high"
        and (grade == "incorrect" or causes["forbidden_asserted"])
    ):
        flags.append("high_confidence_error")
    if causes["open_review_items"]:
        flags.append("needs_cause_review")
    if causes["review"]["status"] in ("rejected_incomplete", "rejected_stale"):
        flags.append("ruling_rejected")
    if unaudited and (
        provisional.get("refs_pending_review") or any(r.get("needs_review") for r in provisional.get("refs", []))
    ):
        flags.append("provisional_needs_citation_review")
    if raw_mismatch:
        flags.append("stored_text_differs_from_raw_output")
    if comparison != "verified":
        flags.append("provenance_gap")
    return {
        "attempt_id": attempt.attempt_id,
        "scenario_id": attempt.scenario_id,
        "repeat": attempt.repeat,
        "sweep_id": attempt.sweep_id,
        "rerun_of": attempt.rerun_of,
        "status": attempt.status,
        "failure_reason": None if completed else attempt.status,
        "has_hypothesis": bool(text),
        "accuracy": causes,
        # No verdict until there is one: a run awaiting its ruling is neither correct nor not-correct.
        "strictly_correct": None if grade == "needs-review" else grade == "correct",
        "comparison_status": comparison,
        "citations": citations,
        "confidence": confidence,
        "latency": _latency(finished),
        "usage": usage,
        "cost": _cost(usage, ctx.prices),
        "provenance": prov,
        "flags": flags,
        "source_sha256": hashlib.sha256(canonical([attempt.started, finished])).hexdigest(),
    }


# ---------------------------------------------------------------------------
# Aggregates
# ---------------------------------------------------------------------------


def _percentile(values: list[int], p: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(p * (len(ordered) - 1))))]


def _citation_summary(rows: list[dict[str, Any]], final: bool) -> dict[str, Any]:
    required = [r for r in rows if r["citations"]["audit"]["status"] != "not_applicable"]
    statuses = [r["citations"]["audit"]["status"] for r in required]
    with_hyp = sum(r["has_hypothesis"] for r in rows)
    out: dict[str, Any] = {
        "coverage": {
            "required": len(required),
            **{status: statuses.count(status) for status in AUDIT_STATUSES},
            "not_applicable": len(rows) - len(required),
        },
        "final": final,
        "denominators": {"runs": len(rows), "runs_with_a_hypothesis": with_hyp},
        "results": None,
        "integrity": None,
        **dict.fromkeys(CITATION_COUNTS),
        "resolved_share": None,
    }
    if not final:
        return out
    results = [r["citations"]["result"] for r in required]
    totals = {name: sum(r["citations"][name] for r in required) for name in CITATION_COUNTS}
    passes = results.count("pass")
    out.update(totals)
    out["results"] = {result: results.count(result) for result in ("pass", "fail", "none")}
    out["integrity"] = {
        "pass_runs": passes,
        "runs_with_a_hypothesis": with_hyp,
        "value": passes / with_hyp if with_hyp else None,
    }
    out["resolved_share"] = totals["refs_resolved"] / totals["refs_total"] if totals["refs_total"] else None
    return out


def aggregate(rows: list[dict[str, Any]], citations_final: bool | None = None) -> dict[str, Any]:
    """Every run stays in every denominator. A figure that depends on a ruling is withheld (None) until every
    ruling it needs is in, and the pending counts are reported beside it (docs/decision-log.md D-1).

    `citations_final` says whether the whole scored set is audited. A group inside it publishes no citation figure
    while any other attempt is still waiting; left out, the rows given are the whole set."""
    n = len(rows)
    succeeded = [r for r in rows if r["status"] == "completed"]
    times = [
        r["latency"]["to_completion_ms"] for r in succeeded if isinstance(r["latency"].get("to_completion_ms"), int)
    ]
    failed_times = [
        r["latency"]["to_completion_ms"]
        for r in rows
        if r["status"] != "completed" and isinstance(r["latency"].get("to_completion_ms"), int)
    ]
    with_hyp = [r for r in rows if r["has_hypothesis"]]
    reviews = [r["accuracy"]["review"]["status"] for r in rows]
    # Accuracy needs a ruling for every run that finished with an answer. The false-cause figure also needs one
    # for any failed run that produced text, because that text can still assert a forbidden cause.
    accuracy_pending = sum(
        r["status"] == "completed" and r["has_hypothesis"] and r["accuracy"]["grade_of_record"] is None for r in rows
    )
    false_cause_pending = sum(r["accuracy"]["review"]["status"] in _AWAITING for r in rows)
    accuracy_final = accuracy_pending == 0
    false_cause_final = false_cause_pending == 0

    def final(value: Any, ok: bool) -> Any:
        return value if ok else None

    # Accuracy by confidence follows the same provenance rule as the headline: verified runs in one table, the
    # rest in a provisional one.
    by_conf: dict[str, dict[str, int]] = {}
    by_conf_provisional: dict[str, dict[str, int]] = {}
    for r in rows:
        if r["confidence"]["state"] == "stated":
            table = by_conf if r["comparison_status"] == "verified" else by_conf_provisional
            bucket = table.setdefault(r["confidence"]["value"], {"n": 0, "correct": 0})
            bucket["n"] += 1
            bucket["correct"] += r["strictly_correct"] is True
    costs = [r["cost"]["cost"] for r in rows]
    tokens = [
        count
        for r in rows
        if r["usage"].get("available")
        for count in (r["usage"]["prompt_tokens_known"], r["usage"]["completion_tokens_known"])
        if count is not None
    ]
    compared = [r for r in rows if r["accuracy"]["review"]["status"] == "ruled"]
    return {
        "n": n,
        "reruns": sum(1 for r in rows if r["rerun_of"]),
        "status_counts": _counts(r["status"] for r in rows),
        "grades": _counts(r["accuracy"]["grade"] for r in rows),
        "review": {
            "status_counts": _counts(reviews),
            "needs_ruling": sum(r["accuracy"]["review"]["status"] != "not_required" for r in rows),
            "pending_for_accuracy": accuracy_pending,
            "pending_for_false_cause": false_cause_pending,
            "accuracy_final": accuracy_final,
            "false_cause_final": false_cause_final,
        },
        # Only runs whose fixture and rubric versions were checked count towards a headline; the others are
        # provisional until their versions can be verified.
        "strictly_correct": final(
            sum(r["strictly_correct"] is True and r["comparison_status"] == "verified" for r in rows), accuracy_final
        ),
        "strictly_correct_provisional": final(
            sum(r["strictly_correct"] is True and r["comparison_status"] != "verified" for r in rows), accuracy_final
        ),
        "comparison_status": _counts(r["comparison_status"] for r in rows),
        "partial": final(sum(r["accuracy"]["grade"] == "partial" for r in rows), accuracy_final),
        "needs_cause_review": sum(bool(r["accuracy"]["open_review_items"]) for r in rows),
        "false_cause_runs": final(sum(bool(r["accuracy"]["forbidden_asserted"]) for r in rows), false_cause_final),
        # The automatic readings stay on each run as annotations. They are not totalled here: a total of
        # unreviewed readings would read as a result. This only counts where a ruling and the rules disagreed.
        "provisional_vs_ruling": {
            "runs_compared": len(compared),
            # A failed run is incorrect whatever anyone reads in it, so only usable runs can disagree on grade.
            "grade_differs": sum(
                r["status"] == "completed" and r["accuracy"]["provisional"]["grade"] != r["accuracy"]["grade"]
                for r in compared
            ),
            "forbidden_differs": sum(
                sorted(r["accuracy"]["provisional"]["forbidden_asserted"])
                != sorted(r["accuracy"]["forbidden_asserted"])
                for r in compared
            ),
        },
        "citations": _citation_summary(rows, citations_complete(rows) if citations_final is None else citations_final),
        "runs_with_a_hypothesis": len(with_hyp),
        "confidence_states": _counts(r["confidence"]["state"] for r in rows),
        "accuracy_by_stated_confidence": final(by_conf, accuracy_final),
        "accuracy_by_stated_confidence_provisional": final(by_conf_provisional, accuracy_final),
        "overconfident_wrong": final(sum("high_confidence_error" in r["flags"] for r in rows), accuracy_final),
        "latency_successful_ms": {
            "n": len(times),
            "median": statistics.median(times) if times else None,
            "p90": _percentile(times, 0.9),
        },
        "latency_failed_ms": {"n": len(failed_times), "values": sorted(failed_times)},
        "tokens_known_total": sum(tokens) if tokens else None,
        "tokens_all_complete": all(r["usage"].get("tokens_complete") for r in rows) if rows else None,
        "cost_known": sum(c is not None for c in costs),
        "cost_total_rows": n,
    }


_AWAITING = ("pending", "rejected_incomplete", "rejected_stale")


def _counts(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


def method_provenance() -> dict[str, Any]:
    try:
        data = METHOD_DOC.read_bytes()
    except OSError:
        return {"document": "docs/benchmark-method.md", "sha256": None, "note": "the method document was not found"}
    return {"document": "docs/benchmark-method.md", "sha256": digest(data), "scorer_version": SCORER_VERSION}
