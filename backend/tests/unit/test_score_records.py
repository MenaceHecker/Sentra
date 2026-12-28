"""Record validation and per-attempt scoring (docs/benchmark-method.md sections 5 to 8, task item 8).

Records are synthetic files in a temporary directory, shaped like the collection harness writes them.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from evaluation.records import read_records
from evaluation.selection import load_manifest
from evaluator import score_records as sr
from evaluator import score_review as review
from evaluator.schemas import AnswerKey

from tests.scoring_support import (
    ALL_BLOCKS,
    aid,
    finished,
    good_attempt,
    investigation,
    key_for,
    make_ruling,
    model_call,
    started,
    usage,
    write_sweep,
)

MANIFEST = load_manifest()
PRICES = {"read_on": "2026-12-01", "models": {"model-x": {"input": 3.0, "output": 15.0}}}


def ctx(prices: Any = None) -> sr.Context:
    key = AnswerKey.model_validate(key_for("checkout-500s"))
    return sr.Context(
        keys={"checkout-500s": key, "payments-timeout": AnswerKey.model_validate(key_for("payments-timeout"))},
        keyset=SimpleNamespace(keys_version="k1"),
        decisions={},
        prices=prices,
        foreign={},
    )


def final_text(end: dict[str, Any]) -> str:
    hypothesis = end["investigation"]["hypotheses"][-1]
    return f"{hypothesis['summary']}\n{hypothesis['reasoning']}".strip()


def attempt_from(start: dict[str, Any], end: dict[str, Any] | None, sweep: str = "sw") -> sr.Attempt:
    return sr.Attempt(
        start["attempt_id"], start["scenario_id"], start["repeat"], sweep, 1, start, end, start.get("rerun_of")
    )


def scored(
    start: dict[str, Any], end: dict[str, Any] | None, *, ruling: dict[str, Any] | None = None, **kw: Any
) -> dict[str, Any]:
    """Scores one attempt. `ruling` is passed to make_ruling and filed as the human ruling for this attempt."""
    context = ctx(**kw)
    if ruling is not None and end is not None:
        context.rulings[start["attempt_id"]] = make_ruling(
            start["attempt_id"], final_text(end), start["scenario_id"], **ruling
        )
    return sr.score_attempt(attempt_from(start, end), context)


RIGHT = {"true_cause": "asserted"}
LEAK = {"true_cause": "asserted", "forbidden": {"forbidden:0": "asserted"}}


# --- loading and validation ------------------------------------------------------------------------------


def test_a_valid_sweep_loads_with_a_digest_and_every_attempt(tmp_path: Path) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1), good_attempt(2, "payments-timeout")])

    loaded = sr.load_sweeps([path], MANIFEST)

    assert [a.attempt_id for a in loaded.attempts] == [aid(1), aid(2)]
    assert loaded.files[0]["sha256"] == sr.digest(path.read_bytes())
    # These records carry no retry provenance, which is reported for each attempt and is the only finding.
    assert [f["code"] for f in loaded.findings] == ["retry_provenance_absent"] * 2


def test_loading_never_changes_the_records_file(tmp_path: Path) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1)])
    before = path.read_bytes()

    sr.load_sweeps([path], MANIFEST)

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p, t: p.write_text(t.replace('"seq": 3', '"seq": 9')),
        lambda p, t: p.write_text(t.replace('"manifest_version": 1', '"manifest_version": 7')),
        lambda p, t: p.write_text("\n".join(t.splitlines()[:1] + ["{not json"] + t.splitlines()[1:]) + "\n"),
        lambda p, t: p.write_text(""),
    ],
    ids=["seq-gap", "manifest-version", "interior-corruption", "empty"],
)
def test_structure_and_version_problems_are_refused(tmp_path: Path, mutate: Any) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1)])
    mutate(path, path.read_text())

    with pytest.raises(sr.ScoreError):
        sr.load_sweeps([path], MANIFEST)


def test_a_file_name_that_does_not_match_its_sweep_is_refused(tmp_path: Path) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1)])
    renamed = path.rename(tmp_path / "sweep-other.jsonl")

    with pytest.raises(sr.ScoreError, match="file name"):
        sr.load_sweeps([renamed], MANIFEST)


def test_a_held_back_or_unknown_scenario_in_the_records_is_refused(tmp_path: Path) -> None:
    held = write_sweep(tmp_path / "a", "s1", [(started(aid(1), "sx-n01", split="held_back"), None)])
    wrong_split = write_sweep(tmp_path / "b", "s2", [(started(aid(2), "sx-n01"), None)])
    unknown = write_sweep(tmp_path / "c", "s3", [(started(aid(3), "checkout-500s") | {"scenario_id": "nope"}, None)])

    for path in (held, wrong_split, unknown):
        with pytest.raises(sr.ScoreError):
            sr.load_sweeps([path], MANIFEST)


@pytest.mark.parametrize("config", [None, {}, "harness 8"])
def test_records_that_state_no_configuration_are_refused(tmp_path: Path, config: Any) -> None:
    start, end = good_attempt(1)
    path = write_sweep(tmp_path, "s1", [(start | {"config": config}, end)])
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[0]["config"] = config
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    with pytest.raises(sr.ScoreError, match="missing or different configuration"):
        sr.load_sweeps([path], MANIFEST)


def test_records_files_from_different_configurations_are_refused(tmp_path: Path) -> None:
    old = write_sweep(tmp_path / "a", "s1", [good_attempt(1)])
    new = write_sweep(tmp_path / "b", "s2", [good_attempt(2, "payments-timeout")])
    sr.load_sweeps([old, new], MANIFEST)

    lines = [json.loads(line) for line in new.read_text().splitlines()]
    lines[0]["config"] = {"harness_version": "8"}
    new.write_text("".join(json.dumps(line) + "\n" for line in lines))

    with pytest.raises(sr.ScoreError, match="different configuration"):
        sr.load_sweeps([old, new], MANIFEST)
    # The same records are accepted on their own only while every attempt agrees with its sweep.
    with pytest.raises(sr.ScoreError, match="different configuration"):
        sr.load_sweeps([new], MANIFEST)


@pytest.mark.parametrize("config", [{"harness_version": "8"}, None])
def test_an_attempt_that_differs_from_its_sweep_is_refused(tmp_path: Path, config: Any) -> None:
    start, end = good_attempt(1)
    path = write_sweep(tmp_path, "s1", [(start | {"config": config}, end)])

    with pytest.raises(sr.ScoreError, match="different configuration"):
        sr.load_sweeps([path], MANIFEST)


def test_duplicate_attempts_across_files_and_orphan_finishes_are_refused(tmp_path: Path) -> None:
    a = write_sweep(tmp_path / "a", "s1", [good_attempt(1)])
    b = write_sweep(tmp_path / "b", "s2", [good_attempt(1)])
    with pytest.raises(sr.ScoreError, match="more than once"):
        sr.load_sweeps([a, b], MANIFEST)
    orphan = write_sweep(tmp_path / "c", "s3", [(started(aid(5), "checkout-500s"), None)])
    orphan.write_text(
        orphan.read_text()
        + json.dumps(
            {"seq": 4, "sweep_id": "s3", "type": "attempt_finished", "attempt_id": aid(9), "status": "completed"}
        )
        + "\n"
    )
    with pytest.raises(sr.ScoreError, match="no start record"):
        sr.load_sweeps([orphan], MANIFEST)


def test_the_same_sweep_supplied_twice_is_refused(tmp_path: Path) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1)])

    with pytest.raises(sr.ScoreError, match="twice"):
        sr.load_sweeps([path, path], MANIFEST)


# --- failures, incomplete attempts and reruns are all retained --------------------------------------------------


def test_an_attempt_with_no_finish_record_is_kept_as_incomplete(tmp_path: Path) -> None:
    path = write_sweep(tmp_path, "s1", [(started(aid(1), "checkout-500s"), None)], finish=False)

    loaded = sr.load_sweeps([path], MANIFEST)
    row = sr.score_attempt(loaded.attempts[0], ctx())

    assert row["status"] == "no_finish_record" and row["accuracy"]["grade"] == "incorrect"
    assert {"failed_or_incomplete"} <= set(row["flags"])
    assert {f["code"] for f in loaded.findings} == {"attempt_incomplete", "sweep_not_finished"}


def test_planned_attempts_that_never_started_are_reported_not_dropped(tmp_path: Path) -> None:
    path = write_sweep(
        tmp_path, "s1", [good_attempt(1)], plan=[("checkout-500s", 1), ("checkout-500s", 2), ("payments-timeout", 1)]
    )

    findings = sr.load_sweeps([path], MANIFEST).findings

    assert sorted((f["scenario_id"], f["repeat"]) for f in findings if f["code"] == "planned_not_started") == [
        ("checkout-500s", 2),
        ("payments-timeout", 1),
    ]


def test_a_failed_attempt_and_its_rerun_are_two_separate_scored_attempts(tmp_path: Path) -> None:
    failed = (started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", status="investigation_failed"))
    first = write_sweep(tmp_path / "a", "s1", [failed])
    rerun = good_attempt(2, verified=True)
    link = {"sweep_id": "s1", "attempt_id": aid(1)}
    rerun = ({**rerun[0], "rerun_of": link}, rerun[1])
    second = write_sweep(tmp_path / "b", "s2", [rerun])

    loaded = sr.load_sweeps([first, second], MANIFEST)
    context = ctx()
    second_text = final_text(rerun[1])
    context.rulings[aid(2)] = make_ruling(aid(2), second_text)
    rows = [sr.score_attempt(a, context) for a in loaded.attempts]
    summary = sr.aggregate(rows)

    assert [r["status"] for r in rows] == ["investigation_failed", "completed"]
    assert rows[1]["rerun_of"] == {"sweep_id": "s1", "attempt_id": aid(1)}
    assert summary["n"] == 2 and summary["strictly_correct"] == 1 and summary["reruns"] == 1
    assert summary["grades"] == {"correct": 1, "incorrect": 1}  # the failure is not replaced by its rerun


@pytest.mark.parametrize(
    ("link", "message"),
    [
        ({"sweep_id": "zzz", "attempt_id": aid(1)}, "wrong sweep"),
        ({"sweep_id": "s1", "attempt_id": aid(1)}, "different scenario"),
    ],
)
def test_a_rerun_link_to_the_wrong_sweep_or_scenario_is_refused(
    tmp_path: Path, link: dict[str, str], message: str
) -> None:
    first = write_sweep(
        tmp_path / "a",
        "s1",
        [(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", status="sse_failed"))],
    )
    scenario = "checkout-500s" if message == "wrong sweep" else "payments-timeout"
    second = write_sweep(tmp_path / "b", "s2", [(started(aid(2), scenario, rerun_of=link), None)])

    with pytest.raises(sr.ScoreError, match=message):
        sr.load_sweeps([first, second], MANIFEST)


def test_a_rerun_whose_target_was_not_supplied_is_reported_not_invented(tmp_path: Path) -> None:
    path = write_sweep(
        tmp_path, "s2", [(started(aid(2), "checkout-500s", rerun_of={"sweep_id": "s1", "attempt_id": aid(1)}), None)]
    )

    findings = sr.load_sweeps([path], MANIFEST).findings

    assert "rerun_target_not_supplied" in {f["code"] for f in findings}


def test_a_rerun_of_a_completed_attempt_is_flagged(tmp_path: Path) -> None:
    first = write_sweep(tmp_path / "a", "s1", [good_attempt(1)])
    second = write_sweep(
        tmp_path / "b",
        "s2",
        [(started(aid(2), "checkout-500s", rerun_of={"sweep_id": "s1", "attempt_id": aid(1)}), None)],
    )

    assert "rerun_of_completed_attempt" in {f["code"] for f in sr.load_sweeps([first, second], MANIFEST).findings}


def test_two_repeats_that_disagree_are_reported_as_disagreeing() -> None:
    right = scored(*good_attempt(1), ruling=RIGHT)
    wrong = scored(*good_attempt(2, summary="A memory leak is the cause."), ruling=LEAK)

    assert right["accuracy"]["grade"] == "correct" and wrong["accuracy"]["grade"] == "incorrect"
    table = sr.aggregate([right, wrong])
    assert table["strictly_correct"] == 0 and table["strictly_correct_provisional"] == 1  # versions unverified


# --- confidence (section 5) -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "stored", "state", "value"),
    [
        ("CONFIDENCE: high", "high", "stated", "high"),
        ("CONFIDENCE: low", "low", "stated", "low"),
        (None, "low", "missing", None),
        ("CONFIDENCE: MEDIUM", "medium", "stated", "medium"),
    ],
)
def test_confidence_is_read_from_the_raw_output_not_the_stored_value(
    line: str | None, stored: str, state: str, value: str | None
) -> None:
    inv = investigation("The certificate expired.", confidence_line=line, stored_confidence=stored)

    result = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))["confidence"]

    assert (result["state"], result["value"]) == (state, value)


def test_a_stored_low_that_was_never_stated_is_missing_and_a_stated_low_is_stated() -> None:
    missing = investigation("x", confidence_line=None, stored_confidence="low")
    stated = investigation("x", confidence_line="CONFIDENCE: low", stored_confidence="low")

    assert sr.confidence_state(missing["final_text"], missing["hypotheses"][0], False)["state"] == "missing"
    assert sr.confidence_state(stated["final_text"], stated["hypotheses"][0], True)["state"] == "stated"


def test_no_hypothesis_is_not_applicable_and_uncaptured_raw_output_is_unavailable() -> None:
    assert sr.confidence_state(None, None, None)["state"] == "not-applicable"
    assert sr.confidence_state(None, {"confidence": "low"}, None)["state"] == "unavailable"
    assert (
        sr.confidence_state("CONFIDENCE: low\nCONFIDENCE: high", {"confidence": "high"}, None)["state"] == "ambiguous"
    )


def test_a_harness_flag_that_disagrees_with_the_raw_output_is_noted() -> None:
    result = sr.confidence_state("no confidence here", {"confidence": "low"}, True)

    assert result["state"] == "missing" and "disagrees" in result["note"]


def test_a_high_confidence_wrong_answer_is_flagged_for_written_review() -> None:
    row = scored(*good_attempt(1, summary="A memory leak is the cause."), ruling=LEAK)

    assert "high_confidence_error" in row["flags"] and "forbidden_cause_assertion" in row["flags"]
    assert sr.aggregate([row])["overconfident_wrong"] == 1


def test_accuracy_by_stated_confidence_leaves_missing_runs_out_and_keeps_unverified_runs_apart() -> None:
    verified = scored(*good_attempt(1, verified=True), ruling=RIGHT)
    unverified = scored(*good_attempt(3), ruling=RIGHT)
    unstated = scored(
        started(aid(2), "checkout-500s"),
        finished(aid(2), "checkout-500s", inv=investigation("The certificate expired.", confidence_line=None)),
        ruling=RIGHT,
    )

    table = sr.aggregate([verified, unverified, unstated])

    assert table["accuracy_by_stated_confidence"] == {"high": {"n": 1, "correct": 1}}
    assert table["accuracy_by_stated_confidence_provisional"] == {"high": {"n": 1, "correct": 1}}
    assert table["confidence_states"] == {"missing": 1, "stated": 2}


# --- usage, retries and cost (sections 7 and 8) ---------------------------------------------------------------


def doc_example_calls() -> list[dict[str, Any]]:
    return [
        model_call(1, use=usage(4000, 500)),
        model_call(2, outcome="api_error", use=usage(4200, 0)),
        model_call(3, use=usage(4200, 600)),
        model_call(4, ALL_BLOCKS, use=None),
    ]


def test_the_method_documents_token_example_keeps_unknowns_and_lower_bounds() -> None:
    inv = investigation("The certificate expired.", calls=doc_example_calls())
    row = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))
    usage_row = row["usage"]

    assert usage_row["model_calls"] == 4 and usage_row["counted_model_calls"] == 4
    assert (usage_row["prompt_tokens_known"], usage_row["completion_tokens_known"]) == (12400, 1100)
    assert usage_row["tokens_complete"] is False and usage_row["calls_without_usage"] == [4]
    assert usage_row["retries"] is None and "not" in usage_row["retries_note"]  # a relationship is never inferred
    assert row["cost"]["cost"] is None and row["cost"]["cost_lower_bound"] is None


def test_cost_is_null_with_a_lower_bound_when_a_call_is_unknown_and_exact_when_all_are_known() -> None:
    inv = investigation("The certificate expired.", calls=doc_example_calls())
    row = sr.score_attempt(
        attempt_from(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv)), ctx(prices=PRICES)
    )
    assert row["cost"]["cost"] is None and row["cost"]["cost_lower_bound"] == 0.0537

    complete = investigation(
        "The certificate expired.",
        calls=[model_call(1, use=usage(4000, 500)), model_call(2, ALL_BLOCKS, use=usage(4200, 600))],
    )
    ok = sr.score_attempt(
        attempt_from(started(aid(2), "checkout-500s"), finished(aid(2), "checkout-500s", inv=complete)),
        ctx(prices=PRICES),
    )
    assert ok["cost"]["cost"] == 0.0411 and ok["usage"]["tokens_complete"] is True


def test_a_model_missing_from_the_price_table_is_null_never_zero() -> None:
    inv = investigation(
        "x",
        calls=[
            model_call(1, use=usage(100, 10, model="other")),
            model_call(2, ALL_BLOCKS, use=usage(100, 10, model="other")),
        ],
    )
    row = sr.score_attempt(
        attempt_from(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv)), ctx(prices=PRICES)
    )

    assert row["cost"]["cost"] is None and row["cost"]["calls_without_cost"] == [1, 2]


def test_lower_bound_usage_keeps_totals_as_lower_bounds() -> None:
    inv = investigation("x", calls=[model_call(1, use=usage(100, 10, lower=True)), model_call(2, ALL_BLOCKS)])
    row = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))

    assert row["usage"]["calls_with_lower_bound_usage"] == [1] and row["usage"]["tokens_are_lower_bounds"] is True
    assert row["cost"]["cost"] is None  # no price table


def test_uncounted_calls_are_listed_but_not_summed() -> None:
    inv = investigation("x", calls=[model_call(1, counted=False, outcome="preflight_error"), model_call(2, ALL_BLOCKS)])
    usage_row = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))["usage"]

    assert (usage_row["model_calls"], usage_row["counted_model_calls"], usage_row["attempt_records"]) == (1, 1, 2)
    assert usage_row["uncounted_model_calls"] == 1
    assert usage_row["prompt_tokens_known"] == 4000


def test_hitting_the_call_ceiling_is_reported() -> None:
    inv = investigation("x", calls=[model_call(1, ALL_BLOCKS)])
    inv["errors"] = [{"kind": "budget_exhausted"}]

    assert (
        scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))["usage"]["limit_hit"]
        is True
    )


# --- latency (section 6) ---------------------------------------------------------------------------------


def test_latency_comes_from_the_recorded_events() -> None:
    row = scored(*good_attempt(1))

    assert row["latency"]["to_hypothesis_ms"] == 2000 and row["latency"]["to_completion_ms"] == 2100
    assert row["latency"]["terminal_event"] == "done"


def test_a_run_with_no_hypothesis_event_has_a_null_hypothesis_latency_and_failed_times_are_kept_apart() -> None:
    sse = {"events": [{"type": "tool_call", "t_ms": 50, "data": {}}], "timed_out": True, "total_ms": 600000}
    failed = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", status="sse_timeout", sse=sse))
    ok = scored(*good_attempt(2))

    assert failed["latency"]["to_hypothesis_ms"] is None and failed["latency"]["to_completion_ms"] == 600000
    table = sr.aggregate([failed, ok])
    assert table["latency_successful_ms"] == {"n": 1, "median": 2100, "p90": 2100}
    assert table["latency_failed_ms"] == {"n": 1, "values": [600000]}


def test_missing_timing_data_stays_unmeasured() -> None:
    row = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", status="setup_failed", sse=None))

    assert row["latency"] == {"measured": False, "to_hypothesis_ms": None, "to_completion_ms": None}


# --- provenance ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "expected"),
    [(None, "absent_in_record"), ("d1", "match"), ("d9", "mismatch")],
)
def test_the_fixture_version_in_a_record_is_checked_against_the_key(version: str | None, expected: str) -> None:
    row = scored(*good_attempt(1, fixture_version=version))

    assert row["provenance"]["fixture_version_check"] == expected
    assert "provenance_gap" in row["flags"]  # the collection harness records no rubric version either


def test_a_fully_matching_provenance_raises_no_gap() -> None:
    start, end = good_attempt(1, fixture_version="d1")
    start["rubric_version"] = "r1"

    assert "provenance_gap" not in scored(start, end)["flags"]


def test_the_rubric_version_is_reported_absent_not_invented() -> None:
    row = scored(*good_attempt(1))

    assert row["provenance"]["rubric_version_check"] == "absent_in_record"
    assert row["provenance"]["key_rubric_version"] == "r1"


def test_a_rubric_version_in_a_record_is_compared_with_the_keys() -> None:
    start, end = good_attempt(1)
    start["rubric_version"] = "r1"
    assert scored(start, end)["provenance"]["rubric_version_check"] == "match"
    start["rubric_version"] = "r2"
    assert scored(start, end)["provenance"]["rubric_version_check"] == "mismatch"


def test_the_source_digest_changes_when_the_record_changes() -> None:
    start, end = good_attempt(1)
    first = scored(start, end)["source_sha256"]
    end["status"] = "sse_failed"

    assert scored(start, end)["source_sha256"] != first


def test_a_stored_text_that_differs_from_the_raw_output_is_flagged() -> None:
    start, end = good_attempt(1)
    end["investigation"]["hypotheses"][0]["summary"] = "Something else entirely about the certificate that expired."

    assert "stored_text_differs_from_raw_output" in scored(start, end)["flags"]


def test_flags_cover_failures_and_citation_problems() -> None:
    row = scored(
        *good_attempt(1, summary="ledger-sync fails because the TLS certificate expired; see deploy ffff000."),
        ruling=RIGHT,
    )

    # Without an audit the automatic failure is only a provisional concern, never a citation failure.
    assert "provisional_citation_concern" in row["flags"] and "citation_failure" not in row["flags"]
    assert row["strictly_correct"] is True and row["citations"]["result"] is None
    assert (
        "failed_or_incomplete"
        in scored(started(aid(2), "checkout-500s"), finished(aid(2), "checkout-500s", status="crashed"))["flags"]
    )


def test_the_attempt_record_is_scored_without_modifying_it() -> None:
    start, end = good_attempt(1)
    snapshot = json.dumps([start, end], sort_keys=True)

    scored(start, end)

    assert json.dumps([start, end], sort_keys=True) == snapshot


def test_method_provenance_names_the_document_and_its_digest() -> None:
    method = sr.method_provenance()

    assert method["document"] == "docs/benchmark-method.md" and len(method["sha256"]) == 64


# --- review round 1 --------------------------------------------------------------------------------------


def test_a_held_back_scenario_in_a_plan_a_finish_or_a_result_is_refused(tmp_path: Path) -> None:
    planned = write_sweep(tmp_path / "a", "s1", [good_attempt(1)], plan=[("checkout-500s", 1), ("sx-n01", 1)])
    with pytest.raises(sr.ScoreError, match="held-back"):
        sr.load_sweeps([planned], MANIFEST)

    start, end = good_attempt(2)
    end["scenario_id"] = "sx-n01"
    finish = write_sweep(tmp_path / "b", "s2", [(start, end)])
    with pytest.raises(sr.ScoreError, match="held-back"):
        sr.load_sweeps([finish], MANIFEST)

    start, end = good_attempt(3)
    end["scenario_id"] = "payments-timeout"
    mismatch = write_sweep(tmp_path / "c", "s3", [(start, end)])
    with pytest.raises(sr.ScoreError, match="different scenario or repeat"):
        sr.load_sweeps([mismatch], MANIFEST)

    results = write_sweep(tmp_path / "d", "s4", [good_attempt(4)])
    results.write_text(
        results.read_text().replace('"results": []', '"results": [{"scenario_id": "sx-n03", "repeat": "1"}]')
    )
    with pytest.raises(sr.ScoreError, match="held-back"):
        sr.load_sweeps([results], MANIFEST)


def test_citation_decisions_are_accepted_from_a_file_and_cause_decisions_are_refused(tmp_path: Path) -> None:
    def line(kind: str, item: str, ruling: str) -> str:
        return (
            json.dumps(
                {
                    "decision_id": f"id-{item}",
                    "attempt_id": aid(1),
                    "item": item,
                    "ruling": ruling,
                    "reason": "r",
                    "kind": kind,
                }
            )
            + "\n"
        )

    ok = tmp_path / "ok.jsonl"
    ok.write_text(line("citation", "log-0123456789", "resolved"))
    assert len(sr.load_decisions(ok)[1]) == 1
    # Cause grading is a whole-hypothesis ruling now. A per-item cause decision is refused, never silently ignored.
    for item, ruling in (("semantic", "forbidden:0"), ("forbidden:1", "asserted"), ("true_cause", "not_asserted")):
        bad = tmp_path / f"bad-{item.replace(':', '-')}.jsonl"
        bad.write_text(line("cause", item, ruling))
        with pytest.raises(sr.ScoreError, match="not allowed"):
            sr.load_decisions(bad)


@pytest.mark.parametrize(
    ("kind", "item", "ruling"),
    [
        ("cause", "forbidden:0", "forbidden:0"),
        ("cause", "semantic", "asserted"),
        ("cause", "true_cause", "resolved"),
        ("cause", "anything", "asserted"),
        ("citation", "forbidden:0", "resolved"),
        ("citation", "log-0123456789", "asserted"),
        ("other", "semantic", "true_cause"),
    ],
)
def test_a_ruling_that_does_not_fit_its_item_is_refused(tmp_path: Path, kind: str, item: str, ruling: str) -> None:
    path = tmp_path / "d.jsonl"
    path.write_text(
        json.dumps(
            {"decision_id": "i", "attempt_id": aid(1), "item": item, "ruling": ruling, "reason": "r", "kind": kind}
        )
        + "\n"
    )

    with pytest.raises(sr.ScoreError, match="not allowed"):
        sr.load_decisions(path)


def test_a_paraphrase_the_reviewer_attributes_to_a_forbidden_cause_is_applied_end_to_end(tmp_path: Path) -> None:
    text = "The certificate expired, and the process died because of heap pressure."
    ruling = make_ruling(
        aid(1),
        text,
        other={"made": True, "description": "heap pressure, a leak in all but name", "amounts_to": "forbidden:0"},
    )
    path = tmp_path / "rulings.jsonl"
    path.write_text(json.dumps(ruling) + "\n")
    rulings, _ = review.load_rulings(path)
    key = AnswerKey.model_validate(key_for("checkout-500s"))
    context = sr.Context(
        keys={}, keyset=SimpleNamespace(keys_version="k1"), decisions={}, prices=None, foreign={}, rulings=rulings
    )

    result = sr.grade_causes(aid(1), text, key, context, usable=True)

    assert result["grade"] == "incorrect" and result["forbidden_asserted"] == ["memory leak"]


def test_unverified_provenance_is_provisional_and_a_mismatch_is_invalid_for_comparison() -> None:
    unverified = scored(*good_attempt(1), ruling=RIGHT)
    verified = scored(*good_attempt(2, verified=True), ruling=RIGHT)
    start, end = good_attempt(3, fixture_version="d9")
    mismatch = scored(start, end, ruling=RIGHT)

    assert [r["comparison_status"] for r in (unverified, verified, mismatch)] == [
        "verified" if False else "unverified_provenance",
        "verified",
        "provenance_mismatch",
    ]
    table = sr.aggregate([unverified, verified, mismatch])
    assert table["strictly_correct"] == 1 and table["strictly_correct_provisional"] == 2
    assert table["comparison_status"] == {"provenance_mismatch": 1, "unverified_provenance": 1, "verified": 1}


def test_cached_tokens_without_cache_prices_make_a_call_unpriced_and_out_of_the_lower_bound() -> None:
    cached = usage(1000, 100)
    cached["usage_raw"] = {"input_tokens": 1000, "cache_read_input_tokens": 500}
    inv = investigation("x", calls=[model_call(1, use=cached), model_call(2, ALL_BLOCKS, use=usage(4000, 500))])

    row = sr.score_attempt(
        attempt_from(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv)), ctx(prices=PRICES)
    )

    assert row["cost"]["cost"] is None and row["cost"]["calls_without_cost"] == [1]
    assert row["cost"]["cost_lower_bound"] == 0.0195  # only the call whose tokens are fully known


def test_zero_cache_counters_do_not_make_a_call_unpriced() -> None:
    plain = usage(4000, 500)
    plain["usage_raw"] = {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    inv = investigation("x", calls=[model_call(1, ALL_BLOCKS, use=plain)])

    row = sr.score_attempt(
        attempt_from(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv)), ctx(prices=PRICES)
    )

    assert row["cost"]["cost"] == 0.0195


def test_a_ceiling_refusal_is_listed_but_not_counted_as_a_model_call() -> None:
    calls = [model_call(i, [] if i < 25 else ALL_BLOCKS) for i in range(1, 26)]
    calls.append(model_call(26, counted=False, outcome="budget_exhausted", use=None, context=False))
    inv = investigation("x", calls=calls)
    inv["errors"] = [{"kind": "budget_exhausted"}]

    usage_row = scored(started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", inv=inv))["usage"]

    assert usage_row["model_calls"] == 25 and usage_row["attempt_records"] == 26 and usage_row["limit_hit"] is True


# --- review round 2 --------------------------------------------------------------------------------------


def test_a_record_naming_another_scenarios_fixture_is_not_verified_even_when_the_versions_match() -> None:
    start, end = good_attempt(1, verified=True)
    end["setup"]["fixture_id"] = "payments-timeout"

    row = scored(start, end, ruling=RIGHT)

    assert row["provenance"]["fixture_id_check"] == "mismatch"
    assert row["comparison_status"] == "provenance_mismatch" and "provenance_gap" in row["flags"]
    table = sr.aggregate([row])
    assert table["strictly_correct"] == 0 and table["strictly_correct_provisional"] == 1


def test_a_matching_fixture_id_keeps_a_run_verified() -> None:
    start, end = good_attempt(1, verified=True)
    end["setup"]["fixture_id"] = "checkout-500s"

    assert scored(start, end)["comparison_status"] == "verified"


def test_the_published_hash_and_the_parsed_records_are_the_same_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1, summary="first")])
    first = path.read_bytes()
    second = write_sweep(tmp_path / "other", "s1", [good_attempt(1, summary="second")]).read_bytes()
    reads: list[int] = []
    real = Path.read_bytes

    def change_after_reading(target: Path) -> bytes:
        data = real(target)
        if target == path:
            reads.append(1)
            target.write_bytes(second if data == first else first)
        return data

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", change_after_reading)
        loaded = sr.load_sweeps([path], MANIFEST)

    assert len(reads) == 1
    assert loaded.files[0]["sha256"] == sr.digest(first) and loaded.files[0]["bytes"] == len(first)
    assert loaded.attempts[0].finished["investigation"]["hypotheses"][0]["summary"] == "first"


@pytest.mark.parametrize("tail", [b'{"seq": 9, "type": "x', b'{"a": "\xff'])
def test_a_torn_final_record_is_still_skipped_by_both_readers(tmp_path: Path, tail: bytes) -> None:
    path = write_sweep(tmp_path, "s1", [good_attempt(1)], finish=False)
    whole = read_records(path)
    path.write_bytes(path.read_bytes() + tail)

    assert read_records(path) == whole
    assert [a.attempt_id for a in sr.load_sweeps([path], MANIFEST).attempts] == [aid(1)]


@pytest.mark.parametrize(
    ("block", "code"),
    [
        (None, "retry_provenance_absent"),
        ({"version": 2, "coverage": "complete"}, "retry_provenance_unsupported"),
        ({"version": 1, "coverage": "incomplete"}, "retry_provenance_incomplete"),
        ("complete", "retry_provenance_invalid"),
    ],
)
def test_retries_that_cannot_be_established_are_a_visible_finding(tmp_path: Path, block: Any, code: str) -> None:
    start, end = good_attempt(1)
    if block is not None:
        end["investigation"]["retry_provenance"] = block

    loaded = sr.load_sweeps([write_sweep(tmp_path, "s1", [(start, end)])], MANIFEST)

    assert [f["code"] for f in loaded.findings] == [code]
