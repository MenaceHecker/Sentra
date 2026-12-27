"""Human-run offline scorer for sweep records (docs/benchmark-method.md).

    python -m evaluator.score run --records /abs/sweep-<id>.jsonl [...] --out-dir /abs/out [--scenarios <id> ...]
                                   [--evaluator-dir /abs/dir] [--decisions /abs/decisions.jsonl]
                                   [--rulings /abs/rulings.jsonl] [--prices /abs/prices.json]
    python -m evaluator.score rule --rulings /abs/rulings.jsonl --packets /abs/score-<run>.cause-review.json
                                   --attempt <id> --reviewer <name> --true-cause asserted|not_asserted|cannot_decide
                                   --forbidden forbidden:0=<value> [forbidden:1=<value> ...]
                                   --area yes|no|cannot_decide --other-claim yes|no [--other-claim-what "<text>"]
                                   [--amounts-to none|true_cause|forbidden:<n>] --reason "<why>"
                                   (--amounts-to is required with --other-claim yes)
    python -m evaluator.score audit --ledger /abs/ledger.jsonl --packets /abs/score-<run>.citation-audit.json
                                   --attempt <id> --action status|begin|add|delete|change|split|merge|signoff
                                   [--reviewer <name>] [--ruling <finding>] [--target <occurrence> ...]
                                   [--replacement '<json>' ...] [--reason "<why>"]
    python -m evaluator.score decide --decisions /abs/decisions.jsonl --kind citation --attempt <id>
                                   --item <item> --ruling <ruling> --reason "<why>" [--supersedes <decision id>]

The grade of record for every hypothesis is a whole-hypothesis human ruling (docs/decision-log.md D-1). The
wording rules only produce a provisional annotation. `run` writes one blind packet per hypothesis; `rule` records
a ruling bound to the packet it was made from; a ruling that is incomplete or no longer matches the inputs is
rejected and the run stays `needs-review`.

`run` also writes one citation audit packet per hypothesis (D-3): the complete anonymized text, every evidence block
delivered to that attempt and the scorer's provisional reference inventory. `audit` appends the steps of the
audit to a private ledger: `begin` records that inventory unchanged, corrections are appended on top of it, and an
explicit `signoff` says the audit is complete. A per-reference `decide` record is only a provisional input and
never makes an audit complete.

Nothing here starts a backend, a database, an HTTP call or a model call, and nothing from the runtime is
imported. The order of work is fixed: the requested scenarios are checked against the manifest, the records'
scenarios are checked, and only then are the frozen answer keys read. Output files are created exclusively
outside the repository and never rewritten. Every message printed here is a fixed sentence plus counts, ids
and file names; no record, key, decision or reason text is ever printed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
import traceback
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from evaluation.selection import SelectionError, load_manifest, select_attempts

from evaluator import score_audit as audit
from evaluator import score_citations as cites
from evaluator import score_records as sr
from evaluator import score_review as review
from evaluator import score_text as text_rules
from evaluator.loader import REPO_ROOT, EvaluatorError, _read_strict_json, load_answer_keys


def _outside_repo(raw: str, *, want: str, what: str) -> Path:
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise sr.ScoreError(f"{what} must be an absolute path")
    resolved: Path | None = None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise sr.ScoreError(f"{what} does not exist or cannot be resolved")
    if resolved.is_relative_to(REPO_ROOT):
        raise sr.ScoreError(f"{what} resolves to a location inside the repository; it must be outside")
    if want == "dir" and not resolved.is_dir():
        raise sr.ScoreError(f"{what} is not a directory")
    if want == "file" and not resolved.is_file():
        raise sr.ScoreError(f"{what} is not a regular file")
    return resolved


def _load_prices(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    path = _outside_repo(raw, want="file", what="the price table")
    data = _read_strict_json(path, "price table")
    models = data.get("models")
    ok = isinstance(models, dict) and isinstance(data.get("read_on"), str) and data.get("unit") == "per_million_tokens"
    if ok:
        ok = all(
            isinstance(v, dict)
            and all(
                isinstance(v.get(k), int | float) and not isinstance(v.get(k), bool) and v[k] >= 0
                for k in ("input", "output")
            )
            for v in models.values()
        )
    if not ok:
        raise sr.ScoreError("the price table has an unexpected shape")
    currency = data.get("currency", "USD")
    if not isinstance(currency, str) or not currency:
        raise sr.ScoreError("the price table has an unexpected shape")
    return {
        "read_on": data["read_on"],
        "currency": currency,
        "unit": data["unit"],
        "models": {name: {"input": v["input"], "output": v["output"]} for name, v in models.items()},
    }


def _write_all(fd: int, data: bytes) -> None:
    """Writes every byte before the caller syncs; a write that makes no progress is an error, not a success."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("no progress writing")
        view = view[written:]
    os.fsync(fd)


def _cut_back(fd: int, size: int) -> bool:
    """Undo a write through the descriptor that made it, so no other file can be touched. False if not confirmed."""
    try:
        os.ftruncate(fd, size)
        os.fsync(fd)
    except OSError:
        return False
    return True


def _write_exclusive(directory: Path, name: str, payload: Any) -> str:
    """Create a new output file. A failed write leaves it empty rather than deleted: by then the name may belong
    to someone else's file, and no check before an unlink can rule that out."""
    data = (json.dumps(payload, indent=2, sort_keys=True, default=str, allow_nan=False) + "\n").encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    written = False
    note = ""
    try:
        fd = os.open(directory / name, flags, 0o600)
        _write_all(fd, data)
        written = True
    except BaseException as exc:
        if fd >= 0:
            note = "; an empty file remains" if _cut_back(fd, 0) else "; a partial file may remain"
        if not isinstance(exc, Exception):
            raise  # an interrupt is not turned into a refusal
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                if written:
                    written, note = False, "; the file may not be complete"
    if not written:
        # Raised outside the except block: the original error can carry a private path, so it is not chained.
        raise sr.ScoreError(
            f"an output file could not be created (outputs are never overwritten){note}. "
            "Do not use any output of this run"
        )
    return name


APPENDED, UNCHANGED, UNCERTAIN = "appended", "unchanged", "uncertain"


def _append_private(path: Path, data: bytes) -> str:
    """Append to a private evaluator file. The mode given at creation only applies to a new file, so the opened
    descriptor itself is checked and tightened before any review text goes in.

    Returns APPENDED, UNCHANGED (the record is not in the file) or UNCERTAIN (all or part of it may be). A failed
    write is cut back to the previous size, under a lock so that another command's record is never cut. A failed
    close is UNCERTAIN: the record was synced, but success cannot be claimed. The OSError can carry a private
    path, so it is neither chained nor printed."""
    fd = -1
    size = -1  # known only once nothing but this call's own write can change the file
    outcome = UNCHANGED
    try:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        # A last line that lost its newline would otherwise run into this record.
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data
        _write_all(fd, data)
        outcome = APPENDED
    except BaseException as exc:
        if size >= 0 and not _cut_back(fd, size):
            outcome = UNCERTAIN
        if not isinstance(exc, Exception):
            if outcome == UNCERTAIN:
                print(_append_refusal(outcome, "record"))
            raise
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                if outcome == APPENDED:
                    outcome = UNCERTAIN
    return outcome


def _append_refusal(outcome: str, what: str) -> str:
    if outcome == UNCHANGED:
        return f"REFUSED: the {what} could not be appended; the file is unchanged"
    return (
        f"REFUSED: writing the {what} failed and it is not confirmed undone; all or part of it may be in the file. "
        "Check the file before running anything again"
    )


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _cause_review(
    rows: list[dict[str, Any]], keys: dict[str, Any], by_id: dict[str, sr.Attempt]
) -> list[dict[str, Any]]:
    """One blind packet per hypothesis, whatever the wording rules thought of it and including text from a run that
    failed. The packet holds the complete anonymized final text, never an excerpt, plus the key the reviewer needs
    and the binding a ruling has to carry. The scorer's verdicts are not in it; only the sentences it wants a
    second look at, as plain text, so the reviewer is not anchored. The original text stays in the scores file."""
    items = []
    for row in rows:
        if row["accuracy"]["review"]["status"] == "not_required":
            continue
        attempt = by_id[row["attempt_id"]]
        inv = (attempt.finished or {}).get("investigation") or {}
        hyp = (inv.get("hypotheses") or [{}])[-1]
        text = f"{hyp.get('summary') or ''}\n{hyp.get('reasoning') or ''}".strip()
        anonymized, replaced = text_rules.anonymize(text)
        key = keys[row["scenario_id"]]
        provisional = row["accuracy"]["provisional"]
        attention = [
            text_rules.anonymize(r["sentence"])[0]
            for r in provisional["readings"]
            if r["state"] in ("hedged", "ambiguous", "quoted")
        ]
        attention += [text_rules.anonymize(sentence)[0] for sentence in provisional["unmatched_causal_claims"]]
        items.append(
            {
                "attempt_id": row["attempt_id"],
                "scenario_id": row["scenario_id"],
                "final_text_anonymized": anonymized,
                "anonymization_replacements": replaced,
                "binding": row["accuracy"]["review"]["binding"],
                "forbidden_items": [{"item": i, "label": label} for i, label in review.forbidden_items(key)],
                "attention_sentences": list(dict.fromkeys(attention)),
                "key": {
                    "true_cause": key.true_cause.model_dump(),
                    "forbidden_causes": [c.model_dump() for c in key.forbidden_causes],
                    "unrelated_deploy_phrases": list(key.unrelated_deploy_phrases),
                    "area_terms": list(key.area_terms),
                    "rubric_requirements": list(key.rubric_requirements),
                    "origin_service": key.origin_service,
                    "symptom_services": list(key.symptom_services),
                },
            }
        )
    # The queue is ordered by how much the scorer flagged, so the hardest wording is read first.
    items.sort(key=lambda item: (-len(item["attention_sentences"]), item["attempt_id"]))
    return items


def _citation_packets(rows: list[dict[str, Any]], by_id: dict[str, sr.Attempt]) -> list[dict[str, Any]]:
    """One packet per reference that needs a human: the reference, its sentence, and every delivered block of the
    kind. No answer key and no scenario id. Agent, role and mode words are stripped; originals stay in the scores."""
    packets = []
    for row in rows:
        blocks = sr.attempt_blocks(by_id[row["attempt_id"]]).blocks
        reading = row["citations"]["provisional"]
        wanted = [(r, False) for r in reading.get("refs", []) if r.get("needs_review")] + [
            (u, True) for u in reading.get("unclassified", []) if u["status"] == "pending"
        ]
        for ref, unclassified in wanted:
            kind = None if unclassified else ref["kind"]
            candidates = [b for b in blocks if kind is None or b.kind == kind]
            packets.append(
                {
                    "attempt_id": row["attempt_id"],
                    "ref_id": ref["ref_id"],
                    "reference": text_rules.anonymize(ref.get("text") or "")[0],
                    "sentence": text_rules.anonymize(ref["sentence"])[0],
                    "reason": ref.get("reason") or ref.get("note"),
                    "candidate_blocks": [
                        {"block_id": b.block_id, "kind": b.kind, "text": text_rules.anonymize(b.text)[0]}
                        for b in candidates
                    ],
                    "rulings": sorted(sr.CITATION_RULINGS),
                }
            )
    return packets


def _sentence_spans(sentences: list[str], review_text: str) -> list[tuple[int, int]]:
    """Where each sentence of the original text sits in the anonymized review text, as half open code point
    spans, one per sentence in order so that a repeated sentence keeps its own place. A sentence that cannot be
    found there (an anonymizing replacement can straddle a line break) is given the whole review text rather than
    a guess, which is wider but never wrong."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    for sentence in sentences:
        anonymized = text_rules.anonymize(sentence)[0]
        at = review_text.find(anonymized, cursor)
        if at < 0:
            at = review_text.find(anonymized)
        spans.append((at, at + len(anonymized)) if at >= 0 else (0, len(review_text)))
        if at >= 0:
            cursor = at + len(anonymized)
    return spans


def _mention_spans(ref: cites.Ref, shown: dict[str, Any], sentence: str) -> list[tuple[int, int]]:
    """Where one sentence names a reference more than once, the span of each mention, found by the token that
    identifies it. Empty when it is named at most once, and the sentence itself is then the occurrence. This only
    lists places for the auditor; it changes no reference and no count."""

    def matches(pattern: str, text: str = sentence) -> list[tuple[int, int]]:
        return [m.span() for m in re.finditer(pattern, text, re.IGNORECASE)]

    def words(value: str) -> str:
        return r"(?<!\w)" + r"\s+".join(re.escape(w) for w in value.split()) + r"(?!\w)"

    candidates: list[list[tuple[int, int]]] = []
    if ref.kind == "log":
        stamp = ref.fields.get("stamp")
        # With a message, the quote is what tells one entry from another; a timestamp alone can be shared.
        if stamp is not None and not shown.get("message"):
            candidates.append([span for found, span in cites.find_stamps(sentence) if found == stamp])
        if shown.get("message"):
            candidates.append(
                [
                    m.span()
                    for m in cites.QUOTED.finditer(sentence)
                    if " ".join((m.group(1) or m.group(2)).casefold().split()) == shown["message"].casefold()
                ]
            )
    elif ref.kind == "deploy":
        for token in (shown.get("sha"), shown.get("version")):
            if token:
                candidates.append(matches(r"(?<![\w.])v?" + re.escape(token) + r"(?![\w-]|\.\d)"))
    elif ref.kind == "metric":
        # A name inside a quoted message is part of the message, not a mention of the metric.
        unquoted = cites.QUOTED.sub(lambda m: " " * len(m.group(0)), sentence)
        candidates.append(matches(words(shown["metric"]), unquoted))
    elif shown.get("title"):
        candidates.append(matches(words(shown["title"])))
    else:
        lines = ref.fields.get("lines")
        candidates.append(
            [
                m.span()
                for m in cites.LINES.finditer(sentence)
                if lines and (int(m.group(1)[:9]), int((m.group(2) or m.group(1))[:9])) == tuple(lines)
            ]
        )
    found = next((spans for spans in candidates if len(spans) > 1), [])
    # A timestamp match can take the space after it; a span covers the mention only.
    return [(a, a + len(sentence[a:b].rstrip())) for a, b in found]


def _shared_mentions(
    refs: list[tuple[int, cites.Ref]], spans: list[tuple[int, int]], review_text: str
) -> set[tuple[int, str]]:
    """(sentence number, identity) of each reference whose mentions overlap those of a different reference in the
    same sentence. A shared token cannot be given to either, so both keep the sentence as their occurrence."""
    claimed: dict[int, list[tuple[str, list[tuple[int, int]]]]] = {}
    for number, ref in refs:
        shown = {k: _anonymized(v) for k, v in cites.ledger_fields(ref).items()}
        canonical = audit.try_canonical_fields(ref.kind, shown)
        if canonical is not None:
            start, end = spans[number]
            mentions = _mention_spans(ref, shown, review_text[start:end])
            claimed.setdefault(number, []).append((audit.reference_id(ref.kind, canonical), mentions))
    return {
        (number, identity)
        for number, found in claimed.items()
        for identity, mine in found
        for other, theirs in found
        if other != identity and any(a < d and c < b for a, b in mine for c, d in theirs)
    }


def _read_by_sentence(
    text: str, blocks: list[cites.Block]
) -> tuple[list[tuple[int, cites.Ref]], list[tuple[int, cites.Unclassified]]]:
    """The extractor run on one sentence at a time, so a reference repeated in a later sentence is listed there
    too. Over the whole text it keeps only one of each, which is right for counting and wrong for an inventory."""
    refs: list[tuple[int, cites.Ref]] = []
    unclassified: list[tuple[int, cites.Unclassified]] = []
    for number, sentence in enumerate(text_rules.split_sentences(text)):
        found, unsure = cites.extract_references(sentence, blocks, [sentence])
        refs += [(number, r) for r in found]
        unclassified += [(number, u) for u in unsure]
    return refs, unclassified


_AUTOMATIC_TO_RESOLUTION = {
    "resolved": "resolved",
    "resolved-weak": "resolved_weak",
    "unresolved": "unresolved",
    "ambiguous": "unresolved_ambiguous",
}


def _anonymized(value: Any) -> Any:
    return text_rules.anonymize(value)[0] if isinstance(value, str) else value


def _audit_item(attempt: sr.Attempt, key: Any, keyset: Any) -> dict[str, Any] | None:
    """One citation audit packet for a hypothesis: the complete anonymized text, every evidence block actually
    delivered to this attempt, and the scorer's provisional reference inventory, written in the audit ledger's own
    format so it can be recorded unchanged as the original extraction. Nothing in it is a verdict on the cause, and
    there is no key content or mode word. Text from a failed run is packeted like any other."""
    inv = (attempt.finished or {}).get("investigation") or {}
    hyp = (inv.get("hypotheses") or [{}])[-1]
    text = f"{hyp.get('summary') or ''}\n{hyp.get('reasoning') or ''}".strip()
    if not text:
        return None
    review_text, replaced = text_rules.anonymize(text)
    delivery = sr.attempt_blocks(attempt)
    inputs = sr.audit_inputs(attempt, text, delivery, key, keyset.keys_version)
    delivered, basis = inputs.delivered, inputs.basis()
    shown_blocks = (
        None
        if delivered is None
        else [
            {"block_id": b["block_id"], "kind": b["kind"], "text": text_rules.anonymize(b["text"])[0]}
            for b in delivered
        ]
    )
    basis = replace(
        basis,
        displayed_context_sha256=_displayed_hash(shown_blocks, delivery.counted_calls, delivery.calls_with_context),
    )
    refs, unclassified = _read_by_sentence(text, delivery.blocks)
    spans = _sentence_spans(text_rules.split_sentences(text), review_text)
    whole = (0, len(review_text))
    occurrences: list[dict[str, Any]] = []
    candidates = [
        {
            "sentence": text_rules.anonymize(u.sentence)[0],
            "span": list(spans[number]),
            "reason": text_rules.anonymize(u.reason)[0],
        }
        for number, u in unclassified
    ]
    seen: set[tuple[tuple[int, int], str]] = set()
    rulings: dict[str, tuple[str, list[str]]] = {}
    shared = _shared_mentions(refs, spans, review_text)
    for number, ref in refs:
        # Reference fields are quoted from the text and the evidence, so they get the same anonymizing as the text.
        shown = {k: _anonymized(v) for k, v in cites.ledger_fields(ref).items()}
        canonical = audit.try_canonical_fields(ref.kind, shown)
        sentence_span = spans[number]
        if canonical is None:
            # Not expressible in the ledger's format. It is shown for the auditor to look at, not dropped.
            candidates.append(
                {
                    "sentence": text_rules.anonymize(ref.sentence)[0],
                    "span": list(sentence_span),
                    "reason": "the extractor found a reference the ledger cannot store as it stands",
                }
            )
            continue
        if delivered is None:
            resolution, block_ids, status, note = "unavailable", [], "unverifiable", ""
        else:
            res = cites.resolve(ref, delivery.blocks)
            resolution = _AUTOMATIC_TO_RESOLUTION[res.status]
            block_ids = sorted(res.blocks)
            status, note = res.status, text_rules.anonymize(res.note or "")[0]
            if resolution in ("resolved", "resolved_weak") and not block_ids:
                resolution = "unresolved_ambiguous"
            if resolution == "unresolved":
                block_ids = []
        identity = audit.reference_id(ref.kind, canonical)
        if rulings.setdefault(identity, (resolution, block_ids)) != (resolution, block_ids):
            # The same reference once canonicalized, but read differently here. Both readings are for the auditor.
            candidates.append(
                {
                    "sentence": text_rules.anonymize(ref.sentence)[0],
                    "span": list(sentence_span),
                    "reason": "a second reading of an already listed reference came out differently",
                    "kind": ref.kind,
                    "fields": canonical,
                    "automatic_resolution": resolution,
                    "block_ids": block_ids,
                }
            )
            continue
        start, end = sentence_span
        mentions = [] if sentence_span == whole else _mention_spans(ref, shown, review_text[start:end])
        if (number, identity) in shared:
            mentions = []
        for span in [(start + a, start + b) for a, b in mentions] or [sentence_span]:
            # The same span and reference again is one mention read twice, which the ledger refuses to hold.
            if (span, identity) in seen:
                continue
            seen.add((span, identity))
            occurrences.append(
                {
                    "occ_id": f"e{len(occurrences)}",
                    "start": span[0],
                    "end": span[1],
                    "kind": ref.kind,
                    "fields": canonical,
                    "block_ids": block_ids,
                    "resolution": resolution,
                    "automatic": {"status": status, "note": note, "sentence": text_rules.anonymize(ref.sentence)[0]},
                }
            )
    return {
        "attempt_id": attempt.attempt_id,
        "scenario_id": attempt.scenario_id,
        "review_text": review_text,
        "anonymization_replacements": replaced,
        "delivered_context": {
            "available": delivered is not None,
            "counted_calls": delivery.counted_calls,
            "calls_with_context": delivery.calls_with_context,
            "blocks": shown_blocks or [],
        },
        "provisional_inventory": occurrences,
        "unclassified_candidates": candidates,
        # An occurrence is one place a reference is written; citation counts are over distinct references.
        "occurrence_count": len(occurrences),
        "distinct_reference_count": len({identity for _, identity in seen}),
        "kinds": list(audit.KINDS),
        "resolutions": list(audit.RESOLUTIONS),
        "findings": {action: list(findings) for action, findings in audit.FINDINGS.items()},
        "basis": basis.to_dict(),
    }


def _audit_packets(attempts: list[sr.Attempt], keys: dict[str, Any], keyset: Any) -> list[dict[str, Any]]:
    items = [_audit_item(a, keys[a.scenario_id], keyset) for a in attempts]
    return sorted((i for i in items if i is not None), key=lambda i: i["attempt_id"])


def _load_audit_ledger(raw: str | None) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """The ledger grouped by attempt, and the hash of its bytes. The file is read once, so the hash is always of
    the snapshot that was parsed, whatever happens to the path meanwhile."""
    if raw is None:
        return {}, {"provided": False}
    path = _outside_repo(raw, want="file", what="the audit ledger")
    data = path.read_bytes()
    try:
        grouped = audit.parse_ledger(data)
    except audit.LedgerFileError as exc:
        raise sr.ScoreError(str(exc)) from None
    records = sum(len(r) for r in grouped.values())
    return grouped, {"provided": True, "sha256": sr.digest(data), "bytes": len(data), "records": records}


def run(args: argparse.Namespace) -> int:
    manifest = load_manifest()
    # 1. The requested scenarios, from the manifest alone.
    try:
        select_attempts(args.scenarios, repeats=1, phase=1, manifest=manifest)
    except SelectionError:
        print("REFUSED: scoring in phase 1 accepts only development scenarios that are in the manifest")
        return 2
    out_dir = _outside_repo(args.out_dir, want="dir", what="the output directory")
    paths = [_outside_repo(p, want="file", what=f"records file {i}") for i, p in enumerate(args.records, start=1)]
    # 2. The records, including every scenario they name, before any answer key is opened.
    loaded = sr.load_sweeps(paths, manifest)
    requested = set(args.scenarios) if args.scenarios else None
    attempts = [a for a in loaded.attempts if requested is None or a.scenario_id in requested]
    excluded = len(loaded.attempts) - len(attempts)
    if not attempts:
        print("nothing to score")
        return 0
    decisions, history = sr.load_decisions(
        _outside_repo(args.decisions, want="file", what="the decisions file") if args.decisions else None
    )
    try:
        rulings, rulings_history = review.load_rulings(
            _outside_repo(args.rulings, want="file", what="the rulings file") if args.rulings else None
        )
    except review.RulingFileError as exc:
        raise sr.ScoreError(str(exc)) from None
    except RecursionError:
        raise sr.ScoreError("the rulings file is nested too deeply") from None
    prices = _load_prices(args.prices)
    ledger, ledger_file = _load_audit_ledger(args.audit_ledger)
    # 3. Only now the frozen keys.
    keyset = load_answer_keys(args.evaluator_dir, require_frozen=True)
    keys = {k.scenario_id: k for k in keyset.keys}
    by_id = {a.attempt_id: a for a in attempts}
    foreign = {a.attempt_id: sr.attempt_blocks(a).blocks for a in attempts}
    ctx = sr.Context(
        keys=keys,
        keyset=keyset,
        decisions=decisions,
        prices=prices,
        foreign=foreign,
        rulings=rulings,
        ledger=ledger,
    )
    # A quota failure says nothing about the agent: it is listed, never scored or counted.
    quota_failures = [
        {"attempt_id": a.attempt_id, "scenario_id": a.scenario_id, "repeat": a.repeat}
        for a in attempts
        if a.status == "quota_failed"
    ]
    attempts = [a for a in attempts if a.status != "quota_failed"]
    rows = [sr.score_attempt(a, ctx) for a in attempts]
    # Decided once for the whole scored set, so no scenario publishes a figure while another is unaudited.
    citations_final = sr.citations_complete(rows)

    by_scenario: dict[str, Any] = {}
    for scenario in dict.fromkeys(r["scenario_id"] for r in rows):
        mine = [r for r in rows if r["scenario_id"] == scenario]
        grades = {r["accuracy"]["grade"] for r in mine if r["status"] == "completed"}
        # Repeats cannot be said to agree while any of them is still waiting for a ruling.
        agree = None if "needs-review" in grades else (len(grades) <= 1 if grades else None)
        by_scenario[scenario] = {**sr.aggregate(mine, citations_final), "completed_repeats_agree_on_grade": agree}
    blockers = []
    if any(r["provenance"]["fixture_version_check"] != "match" for r in rows):
        blockers.append(
            {
                "code": "fixture_version_not_comparable",
                "detail": sr._counts(r["provenance"]["fixture_version_check"] for r in rows),
                "note": "records carry no usable fixture version, so the key's fixture version cannot be checked",
            }
        )
    if any(r["provenance"]["rubric_version_check"] != "match" for r in rows):
        blockers.append(
            {
                "code": "rubric_version_absent_in_records",
                "detail": sr._counts(r["provenance"]["rubric_version_check"] for r in rows),
                "note": "collection does not record a rubric version; this scorer does not invent one",
            }
        )
    scores = {
        "scorer_version": sr.SCORER_VERSION,
        "scored_at": datetime.now(UTC).isoformat(),
        "method": sr.method_provenance(),
        "keys": {
            "keys_version": keyset.keys_version,
            "rubric_version": keyset.rubric_version,
            "manifest_version": keyset.manifest_version,
            "frozen": keyset.frozen,
        },
        "inputs": {
            "files": loaded.files,
            "scenarios_requested": args.scenarios,
            "attempts_excluded_by_selection": excluded,
        },
        "findings": loaded.findings,
        "item8_completion_blockers": blockers,
        "decisions_history": history,
        "review": {
            "protocol_version": review.REVIEW_PROTOCOL_VERSION,
            "grade_of_record": "whole-hypothesis human ruling only; the wording rules are provisional annotations",
            "rulings_history": rulings_history,
        },
        "price_table": None
        if prices is None
        else {
            **prices,
            "formula": "(prompt_tokens * input + completion_tokens * output) / 1,000,000 per counted call",
        },
        "citation_audit": {
            "result_of_record": "complete, current ledger audits only; `provisional` readings are not results",
            "protocol_version": audit.AUDIT_PROTOCOL_VERSION,
            "method_version": audit.AUDIT_METHOD_VERSION,
            "anonymization_version": text_rules.ANONYMIZATION_VERSION,
            "ledger": ledger_file,
            "attempts_in_ledger_not_scored": len(set(ledger) - set(by_id)),
        },
        "summary": {"overall": sr.aggregate(rows, citations_final), "by_scenario": by_scenario},
        "attempts": rows,
        "quota_failures": quota_failures,
    }
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    cause = _cause_review(rows, keys, by_id)
    packets = _citation_packets(rows, by_id)
    audit_items = _audit_packets(attempts, keys, keyset)
    written = [
        _write_exclusive(out_dir, f"score-{run_id}.scores.json", scores),
        _write_exclusive(
            out_dir,
            f"score-{run_id}.cause-review.json",
            {
                "scorer_version": sr.SCORER_VERSION,
                "review_protocol_version": review.REVIEW_PROTOCOL_VERSION,
                "anonymization_version": text_rules.ANONYMIZATION_VERSION,
                "items": cause,
            },
        ),
        _write_exclusive(
            out_dir,
            f"score-{run_id}.citation-review.json",
            {
                "scorer_version": sr.SCORER_VERSION,
                "anonymization_version": text_rules.ANONYMIZATION_VERSION,
                "status": "provisional: these per-reference decisions never complete a citation audit",
                "packets": packets,
            },
        ),
        _write_exclusive(
            out_dir,
            f"score-{run_id}.citation-audit.json",
            {
                "scorer_version": sr.SCORER_VERSION,
                "audit_protocol_version": audit.AUDIT_PROTOCOL_VERSION,
                "audit_method_version": audit.AUDIT_METHOD_VERSION,
                "anonymization_version": text_rules.ANONYMIZATION_VERSION,
                "items": audit_items,
            },
        ),
    ]
    flagged = sum(1 for r in rows if r["flags"])
    overall = scores["summary"]["overall"]["review"]
    rejected = sum(r["accuracy"]["review"]["status"].startswith("rejected") for r in rows)
    print(
        f"scored {len(rows)} attempt(s); {flagged} flagged for written review; "
        f"{len(cause)} hypothesis review packet(s); {overall['pending_for_accuracy']} pending for accuracy, "
        f"{overall['pending_for_false_cause']} pending for false-cause; {rejected} ruling(s) rejected; "
        f"{len(packets)} provisional citation packet(s); {len(audit_items)} citation audit packet(s)"
    )
    coverage = scores["summary"]["overall"]["citations"]["coverage"]
    print(
        f"citation audit: {coverage['complete']} of {coverage['required']} complete; "
        f"aggregate citation figures {'final' if citations_final else 'withheld'}"
    )
    for name in written:
        print(f"wrote {name}")
    for blocker in blockers:
        print(f"ITEM 8 BLOCKER: {blocker['code']}")
    return 0


# ---------------------------------------------------------------------------
# decide
# ---------------------------------------------------------------------------


def decide(args: argparse.Namespace) -> int:
    if not sr.ruling_allowed(args.kind, args.item, args.ruling):
        print("REFUSED: that ruling is not allowed for this kind of decision")
        return 2
    if not sr.HEX32.match(args.attempt) or not args.reason.strip() or len(args.reason) > 2000 or not args.item.strip():
        print("REFUSED: an attempt id, an item and a reason are required")
        return 2
    candidate = Path(args.decisions)
    if (
        not candidate.is_absolute()
        or not candidate.parent.is_dir()
        or candidate.parent.resolve().is_relative_to(REPO_ROOT)
    ):
        print("REFUSED: the decisions file must be an absolute path outside the repository")
        return 2
    existing: list[dict[str, Any]] = []
    if candidate.exists():
        _, existing = sr.load_decisions(_outside_repo(args.decisions, want="file", what="the decisions file"))
    if args.supersedes and args.supersedes not in {d["decision_id"] for d in existing}:
        print("REFUSED: the decision it supersedes is not in the file")
        return 2
    line = {
        "decision_id": uuid.uuid4().hex,
        "seq": len(existing) + 1,
        "kind": args.kind,
        "attempt_id": args.attempt,
        "item": args.item,
        "ruling": args.ruling,
        "reason": args.reason.strip(),
        "supersedes": args.supersedes,
        "decided_at": datetime.now(UTC).isoformat(),
        "scorer_version": sr.SCORER_VERSION,
    }
    data = (json.dumps(line, sort_keys=True) + "\n").encode()
    outcome = _append_private(candidate, data)
    if outcome != APPENDED:
        print(_append_refusal(outcome, "decision"))
        return 1
    print(f"recorded decision {line['decision_id']} (line {line['seq']})")
    return 0


def _read_packets(path: Path, label: str) -> dict[str, Any]:
    """A packets file this command wrote earlier, read back as untrusted. It has to be an object holding a list of
    items, with sane nesting and text that can be encoded (JSON escapes such as \\ud800 parse fine but cannot be
    hashed or written). Every failure is a fixed sentence with nothing from the file in it."""
    try:
        data = _read_strict_json(path, label)
    except RecursionError:
        raise sr.ScoreError(f"{label}: nested too deeply") from None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise sr.ScoreError(f"{label}: no list of items")
    if audit.unsafe_text(data):
        raise sr.ScoreError(f"{label}: contains text that cannot be used or is nested too deeply")
    return data


def _select_packet(packets: dict[str, Any], attempt_id: str, label: str) -> Any:
    """The one packet for an attempt, or None. Two packets for one attempt are refused rather than resolved by the
    order of the file."""
    found = [p for p in packets["items"] if isinstance(p, dict) and p.get("attempt_id") == attempt_id]
    if len(found) > 1:
        raise sr.ScoreError(f"{label}: more than one packet for that attempt")
    return found[0] if found else None


def _rule_packet_ok(packet: dict[str, Any]) -> bool:
    forbidden = packet.get("forbidden_items")
    return (
        isinstance(packet.get("scenario_id"), str)
        and isinstance(packet.get("binding"), dict)
        and isinstance(forbidden, list)
        and all(isinstance(e, dict) and isinstance(e.get("item"), str) for e in forbidden)
    )


def rule(args: argparse.Namespace) -> int:
    """Append one whole-hypothesis ruling, bound to the packet the reviewer was shown."""
    attempt_id = args.attempt
    if not review.HEX32.match(attempt_id) or not args.reason.strip() or len(args.reason) > 2000:
        print("REFUSED: an attempt id and a reason are required")
        return 2
    candidate = Path(args.rulings)
    if (
        not candidate.is_absolute()
        or not candidate.parent.is_dir()
        or candidate.parent.resolve().is_relative_to(REPO_ROOT)
    ):
        print("REFUSED: the rulings file must be an absolute path outside the repository")
        return 2
    packets = _read_packets(_outside_repo(args.packets, want="file", what="the review packets"), "review packets")
    packet = _select_packet(packets, attempt_id, "review packets")
    if packet is None:
        print("REFUSED: that attempt has no packet in the review packets file")
        return 2
    if not _rule_packet_ok(packet):
        print("REFUSED: the packet for that attempt is malformed")
        return 2
    forbidden: dict[str, str] = {}
    for pair in args.forbidden:
        item, _, value = pair.partition("=")
        if item in forbidden:
            print("REFUSED: a forbidden cause was ruled on twice")
            return 2
        forbidden[item] = value
    try:
        _, existing = review.load_rulings(
            _outside_repo(args.rulings, want="file", what="the rulings file") if candidate.exists() else None
        )
    except review.RulingFileError as exc:
        raise sr.ScoreError(str(exc)) from None
    made = args.other_claim == "yes"
    # A claim the reviewer reports must be mapped by the reviewer. Defaulting it to "none" would quietly make
    # the judgment for them.
    if made and args.amounts_to is None:
        print("REFUSED: --other-claim yes needs an explicit --amounts-to (none, true_cause or forbidden:<n>)")
        return 2
    if not made and args.amounts_to not in (None, "none"):
        print("REFUSED: --amounts-to only applies when --other-claim is yes")
        return 2
    ruling = {
        "ruling_id": uuid.uuid4().hex,
        "seq": len(existing) + 1,
        "attempt_id": attempt_id,
        "scenario_id": packet["scenario_id"],
        "true_cause": args.true_cause,
        "forbidden": forbidden,
        "area": args.area,
        "other_causal_claim": {
            "made": made,
            "description": (args.other_claim_what or "").strip() if made else "",
            "amounts_to": args.amounts_to if made else "none",
        },
        "reason": args.reason.strip(),
        "reviewer": args.reviewer.strip(),
        "reviewed_at": datetime.now(UTC).isoformat(),
        "protocol_version": review.REVIEW_PROTOCOL_VERSION,
        "binding": packet["binding"],
    }
    items = [entry["item"] for entry in packet["forbidden_items"]]
    problems = review.incomplete_problems(ruling, items)
    if problems:
        print("REFUSED: the ruling is incomplete or not valid: " + ", ".join(problems))
        return 2
    data = (json.dumps(ruling, sort_keys=True) + "\n").encode()
    outcome = _append_private(candidate, data)
    if outcome != APPENDED:
        print(_append_refusal(outcome, "ruling"))
        return 1
    print(f"recorded ruling {ruling['ruling_id']} (line {ruling['seq']})")
    return 0


def _displayed_hash(blocks: list[dict[str, Any]] | None, counted_calls: Any, calls_with_context: Any) -> str:
    """One hash over everything the evidence section of a packet shows: the anonymized blocks and the capture
    counts beside them."""
    payload = {
        "blocks": audit.delivered_context_sha256(blocks),
        "counted_calls": counted_calls,
        "calls_with_context": calls_with_context,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _displayed_evidence_matches(context: Any, basis: audit.AuditBasis) -> bool:
    """The evidence shown to the reviewer is the evidence the packet was bound to: the same keys, availability,
    capture counts, block ids and kinds as what was delivered, and the same anonymized text as when the packet was
    written. Everything is type checked before it is used, because the packet file is not trusted."""
    keys = {"available", "counted_calls", "calls_with_context", "blocks"}
    if not isinstance(context, dict) or set(context) != keys or not isinstance(context["blocks"], list):
        return False
    blocks = context["blocks"]
    if not (_is_count(context["counted_calls"]) and _is_count(context["calls_with_context"])):
        return False
    if context["available"] is not (basis.delivered_kinds is not None):
        return False
    if not all(
        isinstance(b, dict)
        and set(b) == {"block_id", "kind", "text"}
        and all(isinstance(b[k], str) for k in ("block_id", "kind", "text"))
        for b in blocks
    ):
        return False
    if basis.delivered_kinds is None:
        shown = None if blocks == [] else blocks
        if shown is not None:
            return False
    else:
        if (
            len(blocks) != len(basis.delivered_kinds)
            or {b["block_id"]: b["kind"] for b in blocks} != basis.delivered_kinds
        ):
            return False
        shown = blocks
    return (
        _displayed_hash(shown, context["counted_calls"], context["calls_with_context"])
        == basis.displayed_context_sha256
    )


REOPEN_FIELDS = {"ledger_revision", "corrected_inventory_sha256"}


def audit_record(args: argparse.Namespace) -> int:
    """Record one step of a citation audit, or report where an attempt's audit stands.

    Every step is validated against the ledger as it would be after the step, with the same checks the scorer
    applies later (evaluator/score_audit.py), and refused without writing anything if the result would be
    rejected. Nothing here prints a reference, a reason or any text: only fixed words, ids and counts."""
    attempt_id, action = args.attempt, args.action
    if not review.HEX32.match(attempt_id):
        print("REFUSED: an attempt id is required")
        return 2
    candidate = Path(args.ledger)
    if (
        not candidate.is_absolute()
        or not candidate.parent.is_dir()
        or candidate.parent.resolve().is_relative_to(REPO_ROOT)
    ):
        print("REFUSED: the ledger must be an absolute path outside the repository")
        return 2
    header = _read_packets(_outside_repo(args.packets, want="file", what="the audit packets"), "audit packets")
    item = _select_packet(header, attempt_id, "audit packets")
    if item is None:
        print("REFUSED: that attempt has no packet in the audit packets file")
        return 2
    try:
        basis = audit.AuditBasis.from_dict(item.get("basis"))
    except ValueError:
        print("REFUSED: the packet's binding is missing or malformed")
        return 2
    if basis.attempt_id != attempt_id:
        print("REFUSED: the packet's binding is for a different attempt")
        return 2
    if not _displayed_evidence_matches(item.get("delivered_context"), basis):
        print("REFUSED: the displayed evidence does not match the packet's binding")
        return 2
    shown = item.get("review_text")
    if (
        not isinstance(shown, str)
        or len(shown) != basis.review_text_len
        or hashlib.sha256(shown.encode("utf-8")).hexdigest() != basis.review_text_sha256
    ):
        print("REFUSED: the displayed review text does not match the packet's binding")
        return 2
    if (
        header.get("audit_protocol_version") != audit.AUDIT_PROTOCOL_VERSION
        or header.get("audit_method_version") != audit.AUDIT_METHOD_VERSION
        or header.get("anonymization_version") != text_rules.ANONYMIZATION_VERSION
        or basis.anonymization_version != text_rules.ANONYMIZATION_VERSION
    ):
        print("REFUSED: the packets were made for a different audit protocol, method or anonymization version")
        return 2
    try:
        grouped = audit.load_ledger(
            _outside_repo(args.ledger, want="file", what="the ledger") if candidate.exists() else None
        )
    except audit.LedgerFileError as exc:
        raise sr.ScoreError(str(exc)) from None
    records = grouped.get(attempt_id, [])
    state = audit.check_audit(records, basis)
    if action == "status":
        print(f"audit status for {attempt_id}: {state.status}")
        if state.problems:
            print("problems: " + ", ".join(state.problems))
        if state.stale_fields:
            print("stale: " + ", ".join(state.stale_fields))
        if state.working_inventory is not None:
            print(f"{len(state.working_inventory)} reference(s) in the working inventory")
        return 0

    reviewer = (args.reviewer or "").strip()
    if not reviewer or len(reviewer) > 200:
        print("REFUSED: a reviewer is required")
        return 2
    last_seq = max((r["seq"] for rs in grouped.values() for r in rs), default=0)
    now = datetime.now(UTC).isoformat()
    common = {
        "record_id": uuid.uuid4().hex,
        "seq": last_seq + 1,
        "attempt_id": attempt_id,
        "protocol_version": audit.AUDIT_PROTOCOL_VERSION,
    }
    record: dict[str, Any]
    if action == "begin":
        if records:
            print("REFUSED: the audit for this attempt has already begun")
            return 2
        inventory = item.get("provisional_inventory")
        if not isinstance(inventory, list) or not all(isinstance(o, dict) for o in inventory):
            print("REFUSED: the packet has no usable provisional inventory")
            return 2
        record = {
            **common,
            "record_type": "extraction",
            "binding": audit.expected_input_binding(basis),
            "created_at": now,
            "extractor_version": f"scorer-{sr.SCORER_VERSION}",
            # The scorer's own inventory, copied as it stands. Its notes on how it got there stay in the packet.
            "occurrences": [{k: v for k, v in o.items() if k != "automatic"} for o in inventory],
        }
    elif action == "signoff":
        if args.ruling or args.target or args.replacement or args.reason:
            print("REFUSED: a sign-off takes only a reviewer")
            return 2
        binding = audit.signoff_binding(records, basis)
        if binding is None:
            print("REFUSED: there is nothing to sign yet, or the ledger for this attempt is rejected")
            return 2
        record = {
            **common,
            "record_type": "signoff",
            "binding": binding,
            "method_version": audit.AUDIT_METHOD_VERSION,
            "audit_complete": True,
            "reviewer": reviewer,
            "timestamp": now,
        }
    else:
        replacements: list[Any] = []
        for raw in args.replacement or []:
            try:
                replacements.append(json.loads(raw))
            except ValueError:
                print("REFUSED: a replacement is not JSON")
                return 2
        if audit.unsafe_text(replacements):
            print("REFUSED: a replacement holds text that cannot be used")
            return 2
        reason = (args.reason or "").strip()
        if not args.ruling or not reason or len(reason) > 2000:
            print("REFUSED: a correction needs a ruling and a reason")
            return 2
        record = {
            **common,
            "record_type": "correction",
            "binding": audit.expected_input_binding(basis),
            "method_version": audit.AUDIT_METHOD_VERSION,
            "action": action,
            "ruling": args.ruling,
            "targets": list(args.target or []),
            "replacements": replacements,
            "reason": reason,
            "reviewer": reviewer,
            "timestamp": now,
        }
    if action != "begin":
        problems = audit.record_problems(record)
        if problems:
            print("REFUSED: the record is incomplete or not valid: " + ", ".join(problems))
            return 2
    after = audit.check_audit([*records, record], basis)
    # A correction made after a sign-off leaves that sign-off out of date, which is the intended way to reopen a
    # signed audit. Anything else that would be rejected is refused before it is written.
    reopening = after.status == "rejected_stale" and set(after.stale_fields) <= REOPEN_FIELDS and not after.problems
    if (after.status.startswith("rejected") and not reopening) or (action == "signoff" and after.status != "complete"):
        print("REFUSED: the ledger would be rejected: " + ", ".join([*after.problems, *after.stale_fields]))
        return 2
    outcome = _append_private(candidate, (json.dumps(record, sort_keys=True) + "\n").encode())
    if outcome != APPENDED:
        print(_append_refusal(outcome, "record"))
        return 1
    print(f"recorded {record['record_type']} {record['record_id']} (line {record['seq']}); audit is {after.status}")
    return 0


class _QuietParser(argparse.ArgumentParser):
    """argparse quotes the rejected value in its errors. This keeps the usage line and drops the message."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "REFUSED: invalid command line arguments\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _QuietParser(prog="python -m evaluator.score", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--records", nargs="+", required=True)
    r.add_argument("--out-dir", required=True)
    r.add_argument("--scenarios", nargs="+", default=None)
    r.add_argument("--evaluator-dir", default=None)
    r.add_argument("--decisions", default=None)
    r.add_argument("--rulings", default=None)
    r.add_argument("--prices", default=None)
    r.add_argument("--audit-ledger", default=None)
    w = sub.add_parser("rule")
    w.add_argument("--rulings", required=True)
    w.add_argument("--packets", required=True)
    w.add_argument("--attempt", required=True)
    w.add_argument("--reviewer", required=True)
    w.add_argument("--true-cause", required=True, choices=list(review.ASSERTION))
    w.add_argument("--forbidden", nargs="+", required=True)
    w.add_argument("--area", required=True, choices=list(review.AREA))
    w.add_argument("--other-claim", required=True, choices=["yes", "no"])
    w.add_argument("--other-claim-what", default=None)
    w.add_argument("--amounts-to", default=None)
    w.add_argument("--reason", required=True)
    a = sub.add_parser("audit")
    a.add_argument("--ledger", required=True)
    a.add_argument("--packets", required=True)
    a.add_argument("--attempt", required=True)
    a.add_argument("--action", required=True, choices=["status", "begin", *audit.FINDINGS, "signoff"])
    a.add_argument("--reviewer", default=None)
    a.add_argument("--ruling", default=None)
    a.add_argument("--target", nargs="*", default=None)
    a.add_argument("--replacement", action="append", default=None)
    a.add_argument("--reason", default=None)
    d = sub.add_parser("decide")
    d.add_argument("--decisions", required=True)
    d.add_argument("--kind", choices=["citation"], required=True)
    d.add_argument("--attempt", required=True)
    d.add_argument("--item", required=True)
    d.add_argument("--ruling", required=True)
    d.add_argument("--reason", required=True)
    d.add_argument("--supersedes", default=None)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # A null byte would make a later filesystem call raise with the path in the traceback.
    if audit.unsafe_text(raw_argv) or any("\x00" in value for value in raw_argv):
        print("REFUSED: an argument holds text that cannot be used")
        return 2
    args = parser.parse_args(raw_argv)
    if audit.unsafe_text({k: v for k, v in vars(args).items() if isinstance(v, str | list)}):
        print("REFUSED: an argument holds text that cannot be used")
        return 2
    try:
        return {"run": run, "rule": rule, "audit": audit_record, "decide": decide}[args.command](args)
    except (sr.ScoreError, EvaluatorError) as exc:
        print(f"REFUSED: {exc}")
        return 1
    except (UnicodeError, RecursionError):
        # A last guard: nothing from the offending input is printed.
        print("REFUSED: some input holds text that cannot be used or is nested too deeply")
        return 1
    except OSError:
        # For example a path too long to look up. The error text carries the path, so it is not printed.
        print("REFUSED: a file or directory could not be accessed")
        return 1
    except Exception as exc:
        # A record with the wrong shape can fail anywhere in scoring. The message and traceback can quote the
        # input, so only the exception type and the line of code are reported, which is enough to find a bug.
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        where = f"{type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"
        print(f"REFUSED: unexpected input or internal error ({where})")
        return 1


if __name__ == "__main__":
    sys.exit(main())
