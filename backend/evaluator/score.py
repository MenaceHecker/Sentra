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
    python -m evaluator.score decide --decisions /abs/decisions.jsonl --kind citation --attempt <id>
                                   --item <item> --ruling <ruling> --reason "<why>" [--supersedes <decision id>]

The grade of record for every hypothesis is a whole-hypothesis human ruling (docs/decision-log.md D-1). The
wording rules only produce a provisional annotation. `run` writes one blind packet per hypothesis; `rule` records
a ruling bound to the packet it was made from; a ruling that is incomplete or no longer matches the inputs is
rejected and the run stays `needs-review`.

Nothing here starts a backend, a database, an HTTP call or a model call, and nothing from the runtime is
imported. The order of work is fixed: the requested scenarios are checked against the manifest, the records'
scenarios are checked, and only then are the frozen answer keys read. Output files are created exclusively
outside the repository and never rewritten. Every message printed here is a fixed sentence plus counts, ids
and file names; no record, key, decision or reason text is ever printed.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evaluation.selection import SelectionError, load_manifest, select_attempts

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


def _write_exclusive(directory: Path, name: str, payload: Any) -> str:
    data = (json.dumps(payload, indent=2, sort_keys=True, default=str, allow_nan=False) + "\n").encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    failed = False
    try:
        fd = os.open(directory / name, flags, 0o600)
        _write_all(fd, data)
    except OSError:
        failed = True  # the OSError can carry a private path, so it is neither chained nor printed
    finally:
        if fd >= 0:
            os.close(fd)
    if failed:
        raise sr.ScoreError("an output file could not be created (outputs are never overwritten)")
    return name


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
        wanted = [(r, False) for r in row["citations"].get("refs", []) if r.get("needs_review")] + [
            (u, True) for u in row["citations"].get("unclassified", []) if u["status"] == "pending"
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
    prices = _load_prices(args.prices)
    # 3. Only now the frozen keys.
    keyset = load_answer_keys(args.evaluator_dir, require_frozen=True)
    keys = {k.scenario_id: k for k in keyset.keys}
    by_id = {a.attempt_id: a for a in attempts}
    foreign = {a.attempt_id: sr.attempt_blocks(a).blocks for a in attempts}
    ctx = sr.Context(keys=keys, keyset=keyset, decisions=decisions, prices=prices, foreign=foreign, rulings=rulings)
    rows = [sr.score_attempt(a, ctx) for a in attempts]

    by_scenario: dict[str, Any] = {}
    for scenario in dict.fromkeys(r["scenario_id"] for r in rows):
        mine = [r for r in rows if r["scenario_id"] == scenario]
        grades = {r["accuracy"]["grade"] for r in mine if r["status"] == "completed"}
        # Repeats cannot be said to agree while any of them is still waiting for a ruling.
        agree = None if "needs-review" in grades else (len(grades) <= 1 if grades else None)
        by_scenario[scenario] = {**sr.aggregate(mine), "completed_repeats_agree_on_grade": agree}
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
        "summary": {"overall": sr.aggregate(rows), "by_scenario": by_scenario},
        "attempts": rows,
    }
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    cause = _cause_review(rows, keys, by_id)
    packets = _citation_packets(rows, by_id)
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
                "packets": packets,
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
        f"{len(packets)} citation packet(s)"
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
    fd = -1
    failed = False
    try:
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        # The mode above only applies when the file is created. An older, looser file is tightened on the
        # descriptor itself before any review text goes in.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        os.fchmod(fd, 0o600)
        _write_all(fd, data)
    except OSError:
        failed = True
    finally:
        if fd >= 0:
            os.close(fd)
    if failed:
        print("REFUSED: the decision could not be appended")
        return 1
    print(f"recorded decision {line['decision_id']} (line {line['seq']})")
    return 0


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
    packets = _read_strict_json(_outside_repo(args.packets, want="file", what="the review packets"), "review packets")
    packet = next(
        (p for p in packets.get("items", []) if isinstance(p, dict) and p.get("attempt_id") == attempt_id), None
    )
    if packet is None:
        print("REFUSED: that attempt has no packet in the review packets file")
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
    fd = -1
    failed = False
    try:
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        # The mode above only applies when the file is created. An older, looser file is tightened on the
        # descriptor itself before any review text goes in.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        os.fchmod(fd, 0o600)
        _write_all(fd, data)
    except OSError:
        failed = True
    finally:
        if fd >= 0:
            os.close(fd)
    if failed:
        print("REFUSED: the ruling could not be appended")
        return 1
    print(f"recorded ruling {ruling['ruling_id']} (line {ruling['seq']})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluator.score", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--records", nargs="+", required=True)
    r.add_argument("--out-dir", required=True)
    r.add_argument("--scenarios", nargs="+", default=None)
    r.add_argument("--evaluator-dir", default=None)
    r.add_argument("--decisions", default=None)
    r.add_argument("--rulings", default=None)
    r.add_argument("--prices", default=None)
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
    d = sub.add_parser("decide")
    d.add_argument("--decisions", required=True)
    d.add_argument("--kind", choices=["citation"], required=True)
    d.add_argument("--attempt", required=True)
    d.add_argument("--item", required=True)
    d.add_argument("--ruling", required=True)
    d.add_argument("--reason", required=True)
    d.add_argument("--supersedes", default=None)
    args = parser.parse_args(argv)
    try:
        return {"run": run, "rule": rule, "decide": decide}[args.command](args)
    except (sr.ScoreError, EvaluatorError) as exc:
        print(f"REFUSED: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
