"""Whole-hypothesis human rulings are the grade of record (docs/decision-log.md D-1, docs/TASKS.md item 11).

Synthetic keys, texts and rulings only. The wording rules are provisional annotations and are tested in
test_score_text.py; here the point is that a ruling, and only a complete and current ruling, decides.
"""

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from evaluator import score_records as sr
from evaluator import score_review as review
from evaluator.schemas import AnswerKey

from tests.scoring_support import aid, finished, good_attempt, investigation, key_for, make_ruling, started

KEY = AnswerKey.model_validate(key_for("checkout-500s"))
TEXT = "ledger-sync fails because the upstream TLS certificate expired."
NEGLIGIBLE = "The certificate expired. A memory leak is not a negligible contributor."
HEAP = "The certificate expired. A heap leak stopped the worker."
ITEMS = [item for item, _ in review.forbidden_items(KEY)]


def context(ruling: dict[str, Any] | None = None, attempt_id: str = aid(1)) -> sr.Context:
    return sr.Context(
        keys={"checkout-500s": KEY},
        keyset=SimpleNamespace(keys_version="k1"),
        decisions={},
        prices=None,
        foreign={},
        rulings={} if ruling is None else {attempt_id: ruling},
    )


def grade(text: str, ruling: dict[str, Any] | None = None, *, usable: bool = True) -> dict[str, Any]:
    return sr.grade_causes(aid(1), text, KEY, context(ruling), usable=usable)


def ruled(text: str, **kw: Any) -> dict[str, Any]:
    return grade(text, make_ruling(aid(1), text, **kw))


# --- no ruling, no grade ------------------------------------------------------------------------------------------


def test_a_finished_run_with_an_answer_has_no_grade_until_a_ruling_arrives() -> None:
    result = grade(TEXT)

    assert result["grade"] == "needs-review" and result["grade_of_record"] is None
    assert result["review"]["status"] == "pending" and result["open_review_items"] == ["whole_hypothesis"]
    assert result["forbidden_asserted"] == [] and result["true_cause_asserted"] is None
    # The automatic reading is kept, labelled, and is not the grade.
    assert result["provisional"]["label"] == "provisional" and result["provisional"]["grade"] == "correct"


@pytest.mark.parametrize("text", [TEXT, "Latency is elevated across services.", NEGLIGIBLE, HEAP])
def test_every_hypothesis_awaits_review_whatever_the_automatic_reading_says(text: str) -> None:
    assert grade(text)["grade"] == "needs-review"


def test_a_complete_current_ruling_sets_the_grade_of_record() -> None:
    result = ruled(TEXT)

    assert result["grade"] == "correct" == result["grade_of_record"]
    assert result["review"]["status"] == "ruled" and result["open_review_items"] == []
    assert result["review"]["ruling_id"] == make_ruling(aid(1), TEXT)["ruling_id"]


@pytest.mark.parametrize(
    ("ruling", "grade_of_record"),
    [
        ({"true_cause": "asserted"}, "correct"),
        ({"true_cause": "not_asserted", "area": "yes"}, "partial"),
        ({"true_cause": "not_asserted", "area": "no"}, "incorrect"),
        ({"true_cause": "asserted", "forbidden": {"forbidden:1": "asserted"}}, "incorrect"),
    ],
)
def test_the_grade_follows_the_ruling_like_the_method_document_says(
    ruling: dict[str, Any], grade_of_record: str
) -> None:
    assert ruled("any text at all", **ruling)["grade"] == grade_of_record


# --- the conservative mappings ------------------------------------------------------------------------------------


def test_a_forbidden_cause_ruled_cannot_decide_counts_as_asserted() -> None:
    result = ruled(TEXT, forbidden={"forbidden:0": "cannot_decide"})

    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "incorrect"


def test_true_cause_uncertainty_counts_as_not_asserted() -> None:
    result = ruled(TEXT, true_cause="cannot_decide", area="yes")

    assert result["true_cause_asserted"] is False and result["grade"] == "partial"


def test_area_uncertainty_counts_as_not_named() -> None:
    result = ruled(TEXT, true_cause="not_asserted", area="cannot_decide")

    assert result["area_named"] is False and result["grade"] == "incorrect"


def test_another_causal_claim_that_amounts_to_a_listed_cause_counts() -> None:
    claim = {"made": True, "description": "heap pressure", "amounts_to": "forbidden:1"}
    assert ruled(TEXT, other=claim)["forbidden_asserted"] == ["bad deploy"]
    claim = {"made": True, "description": "the peer's credentials lapsed", "amounts_to": "true_cause"}
    assert ruled("The credentials lapsed.", true_cause="not_asserted", other=claim)["grade"] == "correct"
    # A claim that is neither listed cause changes nothing.
    other = {"made": True, "description": "a slow disk", "amounts_to": "none"}
    assert ruled(TEXT, other=other)["grade"] == "correct"


# --- the two parked examples --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "against_the_rules"),
    [
        (NEGLIGIBLE, {"forbidden": {"forbidden:0": "asserted"}}),
        (HEAP, {"other": {"made": True, "description": "a heap leak", "amounts_to": "forbidden:0"}}),
    ],
)
def test_the_parked_examples_await_review_and_the_human_ruling_controls_the_outcome(
    text: str, against_the_rules: dict[str, Any]
) -> None:
    assert grade(text)["grade"] == "needs-review"  # whatever the automatic reading was

    taken_as_a_leak = ruled(text, **against_the_rules)
    assert taken_as_a_leak["grade"] == "incorrect" and taken_as_a_leak["forbidden_asserted"] == ["memory leak"]
    # And the other way: a reviewer who reads it as no leak at all makes the same text correct. The ruling decides.
    assert ruled(text)["grade"] == "correct"


# --- complete-ruling validation -----------------------------------------------------------------------------------


@pytest.mark.parametrize("field", [f for f in review.RULING_FIELDS])
def test_a_ruling_missing_any_field_is_rejected_and_the_run_is_not_graded_automatically(field: str) -> None:
    ruling = make_ruling(aid(1), TEXT)
    del ruling[field]

    result = grade(TEXT, ruling)

    assert result["review"]["status"] == "rejected_incomplete" and f"missing:{field}" in result["review"]["problems"]
    assert result["grade"] == "needs-review" and result["grade_of_record"] is None
    assert result["provisional"]["grade"] == "correct"  # the automatic reading was available and was not used


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"true_cause": "maybe"}, "true_cause_invalid"),
        ({"true_cause": None}, "true_cause_invalid"),
        ({"area": "perhaps"}, "area_invalid"),
        ({"forbidden": {"forbidden:0": "not_asserted"}}, "forbidden_causes_not_exactly_the_key_causes"),
        (
            {"forbidden": {"forbidden:0": "not_asserted", "forbidden:1": "not_asserted", "forbidden:2": "asserted"}},
            "forbidden_causes_not_exactly_the_key_causes",
        ),
        ({"forbidden": {"forbidden:0": "no", "forbidden:1": "not_asserted"}}, "forbidden_value_invalid"),
        ({"forbidden": ["forbidden:0", "forbidden:1"]}, "forbidden_causes_not_exactly_the_key_causes"),
        ({"reason": "   "}, "reason_missing"),
        ({"reviewer": ""}, "reviewer_missing"),
        ({"reviewer": "x" * 101}, "reviewer_missing"),
        ({"reviewed_at": "yesterday"}, "timestamp_invalid"),
        ({"reviewed_at": "2026-12-22T10:00:00"}, "timestamp_invalid"),  # no time zone
        ({"seq": 0}, "seq_invalid"),
        ({"ruling_id": "short"}, "ruling_id_invalid"),
        ({"extra": 1}, "unexpected_fields"),
        ({"other_causal_claim": {"made": True, "description": "", "amounts_to": "none"}}, "other_causal_claim_invalid"),
        (
            {"other_causal_claim": {"made": False, "description": "x", "amounts_to": "none"}},
            "other_causal_claim_invalid",
        ),
        (
            {"other_causal_claim": {"made": False, "description": "", "amounts_to": "true_cause"}},
            "other_causal_claim_invalid",
        ),
        (
            {"other_causal_claim": {"made": True, "description": "x", "amounts_to": "forbidden:9"}},
            "other_causal_claim_invalid",
        ),
        (
            {"other_causal_claim": {"made": "yes", "description": "x", "amounts_to": "none"}},
            "other_causal_claim_invalid",
        ),
        ({"other_causal_claim": {"made": False}}, "other_causal_claim_invalid"),
        ({"protocol_version": "9"}, "protocol_version_disagrees_with_binding"),
    ],
)
def test_a_malformed_ruling_is_rejected_with_a_fixed_code(change: dict[str, Any], problem: str) -> None:
    ruling = make_ruling(aid(1), TEXT)
    ruling.update(change)

    result = grade(TEXT, ruling)

    assert result["review"]["status"] == "rejected_incomplete" and problem in result["review"]["problems"]
    assert result["grade"] == "needs-review"


def test_a_binding_with_a_missing_or_wrongly_typed_field_is_incomplete_not_stale() -> None:
    for broken in ({"key_version": "1"}, {"key_version": True}, {"final_text_sha256": "abc"}, {"attempt_id": "x"}):
        ruling = make_ruling(aid(1), TEXT)
        ruling["binding"] = {**ruling["binding"], **broken}
        assert grade(TEXT, ruling)["review"]["status"] == "rejected_incomplete"
    ruling = make_ruling(aid(1), TEXT)
    del ruling["binding"]["key_content_sha256"]
    assert grade(TEXT, ruling)["review"]["status"] == "rejected_incomplete"
    assert grade(TEXT, make_ruling(aid(1), TEXT, binding="x"))["review"]["status"] == "rejected_incomplete"


def test_a_ruling_that_is_not_an_object_is_rejected() -> None:
    assert grade(TEXT, ["not", "a", "ruling"])["review"]["problems"] == ["not_an_object"]  # type: ignore[arg-type]


def test_problems_never_repeat_ruling_text() -> None:
    ruling = make_ruling(aid(1), TEXT, reason="PRIVATE-REASON", extra="PRIVATE-FIELD")
    ruling["forbidden"] = {"PRIVATE-ITEM": "asserted"}

    problems = json.dumps(grade(TEXT, ruling)["review"]["problems"])

    assert "PRIVATE" not in problems


# --- stale inputs -------------------------------------------------------------------------------------------------


def stale(**change: Any) -> dict[str, Any]:
    ruling = make_ruling(aid(1), TEXT)
    ruling["binding"] = {**ruling["binding"], **change}
    return grade(TEXT, ruling)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("final_text_sha256", "0" * 64),
        ("key_content_sha256", "0" * 64),
        ("key_version", 2),
        ("keys_version", "k2"),
        ("rubric_version", "r2"),
        ("anonymization_version", "2"),
        ("protocol_version", "2"),
        ("scenario_id", "payments-timeout"),
        ("attempt_id", aid(2)),
    ],
)
def test_a_ruling_bound_to_anything_else_is_stale_and_the_run_returns_to_needs_review(field: str, value: Any) -> None:
    ruling = make_ruling(aid(1), TEXT)
    ruling["binding"] = {**ruling["binding"], field: value}
    if field == "protocol_version":
        ruling["protocol_version"] = value

    result = grade(TEXT, ruling)

    assert result["review"]["status"] == "rejected_stale" and result["review"]["stale_fields"] == [field]
    assert result["grade"] == "needs-review" and result["grade_of_record"] is None


def test_a_changed_final_text_makes_the_ruling_stale() -> None:
    ruling = make_ruling(aid(1), TEXT)

    result = grade(TEXT + " One more sentence.", ruling)

    assert result["review"]["status"] == "rejected_stale" and result["review"]["stale_fields"] == ["final_text_sha256"]


def test_a_key_that_changed_with_the_same_version_number_is_stale() -> None:
    ruling = make_ruling(aid(1), TEXT)
    edited = AnswerKey.model_validate(
        {**key_for("checkout-500s"), "forbidden_causes": [{"label": "disk full", "match": ["disk full"]}]}
    )
    assert edited.key_version == KEY.key_version

    result = sr.grade_causes(aid(1), TEXT, edited, context(ruling), usable=True)

    assert result["review"]["status"] == "rejected_stale" and "key_content_sha256" in result["review"]["stale_fields"]


def test_a_ruling_for_another_attempt_or_scenario_never_applies() -> None:
    other_attempt = make_ruling(aid(2), TEXT)
    # filed under attempt 1 by mistake: its own ids disagree with the attempt it was filed under
    assert grade(TEXT, other_attempt)["review"]["status"] == "rejected_stale"
    other_scenario = make_ruling(aid(1), TEXT, "payments-timeout")
    assert "scenario_id" in grade(TEXT, other_scenario)["review"]["stale_fields"]


def test_a_ruling_for_an_attempt_that_was_not_filed_is_not_borrowed_from_another() -> None:
    ctx = context(make_ruling(aid(2), TEXT), attempt_id=aid(2))

    assert sr.grade_causes(aid(1), TEXT, KEY, ctx, usable=True)["review"]["status"] == "pending"


# --- failed, timed-out and missing-answer runs --------------------------------------------------------------------


def test_a_run_with_no_answer_is_incorrect_and_needs_no_ruling() -> None:
    result = grade("", usable=False)

    assert result["grade"] == "incorrect" == result["grade_of_record"]
    assert result["review"]["status"] == "not_required" and result["open_review_items"] == []


@pytest.mark.parametrize("true_cause", ["asserted", "not_asserted", "cannot_decide"])
def test_a_ruling_cannot_lift_a_failed_run_out_of_incorrect(true_cause: str) -> None:
    result = grade(TEXT, make_ruling(aid(1), TEXT, true_cause=true_cause), usable=False)

    assert result["grade"] == "incorrect" == result["grade_of_record"]
    assert result["review"]["status"] == "ruled"


def test_a_failed_runs_hypothesis_text_is_still_reviewed_for_forbidden_causes() -> None:
    text = "The certificate expired and a memory leak is also contributing."
    pending = grade(text, usable=False)
    assert pending["grade"] == "incorrect" and pending["review"]["status"] == "pending"
    assert pending["open_review_items"] == ["whole_hypothesis"]

    ruling = make_ruling(aid(1), text, forbidden={"forbidden:0": "asserted"})
    reviewed = grade(text, ruling, usable=False)
    assert reviewed["grade"] == "incorrect" and reviewed["forbidden_asserted"] == ["memory leak"]


def test_failed_run_grades_are_the_same_with_and_without_rulings_and_with_any_ruling_content() -> None:
    grades = {
        grade(TEXT, make_ruling(aid(1), TEXT, **kw), usable=False)["grade"]
        for kw in ({}, {"true_cause": "not_asserted"}, {"forbidden": {"forbidden:0": "asserted"}})
    }
    assert grades == {"incorrect"} == {grade(TEXT, usable=False)["grade"]}


# --- aggregates: nothing dependent is final until the reviews are in --------------------------------------------


def row(
    n: int, *, summary: str = TEXT, status: str = "completed", ruling: dict[str, Any] | None = None
) -> dict[str, Any]:
    start = started(aid(n), "checkout-500s")
    end = finished(aid(n), "checkout-500s", inv=investigation(summary), status=status)
    ctx = context()
    if ruling is not None:
        ctx.rulings[aid(n)] = make_ruling(aid(n), summary, **ruling)
    attempt = sr.Attempt(aid(n), "checkout-500s", 1, "sw", 1, start, end, None)
    return sr.score_attempt(attempt, ctx)


def test_pending_rulings_withhold_the_dependent_figures_and_every_run_stays_counted() -> None:
    rows = [row(1, ruling={}), row(2), row(3, summary="a memory leak is the cause")]

    table = sr.aggregate(rows)

    assert table["n"] == 3 and table["grades"] == {"correct": 1, "needs-review": 2}
    assert table["review"]["pending_for_accuracy"] == 2 and table["review"]["accuracy_final"] is False
    assert table["review"]["pending_for_false_cause"] == 2 and table["review"]["false_cause_final"] is False
    for withheld in ("strictly_correct", "strictly_correct_provisional", "partial", "false_cause_runs"):
        assert table[withheld] is None, withheld
    assert table["accuracy_by_stated_confidence"] is None and table["overconfident_wrong"] is None
    # Automatic readings are not totalled into any figure. They stay on each run, labelled.
    assert "provisional_automatic" not in table
    assert all(r["accuracy"]["provisional"]["label"] == "provisional" for r in rows)


def test_when_every_ruling_is_in_the_figures_are_final_and_come_from_the_rulings() -> None:
    leak = "a memory leak is the cause"
    rows = [
        row(1, ruling={}),
        row(2, summary=leak, ruling={"true_cause": "not_asserted", "forbidden": {"forbidden:0": "asserted"}}),
        row(3, status="investigation_failed", summary=""),
    ]

    table = sr.aggregate(rows)

    assert table["n"] == 3 and table["grades"] == {"correct": 1, "incorrect": 2}
    assert table["review"]["accuracy_final"] and table["review"]["false_cause_final"]
    assert table["review"]["pending_for_accuracy"] == 0 and table["false_cause_runs"] == 1
    assert table["strictly_correct_provisional"] == 1 and table["strictly_correct"] == 0  # unverified versions
    assert table["review"]["status_counts"] == {"not_required": 1, "ruled": 2}


def test_a_failed_run_that_produced_text_blocks_only_the_false_cause_figure() -> None:
    rows = [row(1, ruling={}), row(2, status="investigation_failed", summary="a memory leak is the cause")]

    review_state = sr.aggregate(rows)

    assert review_state["review"]["accuracy_final"] is True  # the failed run is incorrect with no ruling
    assert review_state["partial"] == 0 and review_state["strictly_correct_provisional"] == 1
    assert review_state["review"]["false_cause_final"] is False and review_state["false_cause_runs"] is None
    assert review_state["review"]["pending_for_false_cause"] == 1


def test_a_rejected_ruling_counts_as_pending_and_is_flagged() -> None:
    bad = row(1)
    start = started(aid(1), "checkout-500s")
    end = finished(aid(1), "checkout-500s", inv=investigation(TEXT))
    ctx = context(make_ruling(aid(1), "an older text"))
    stale_row = sr.score_attempt(sr.Attempt(aid(1), "checkout-500s", 1, "sw", 1, start, end, None), ctx)

    assert "ruling_rejected" in stale_row["flags"] and "needs_cause_review" in stale_row["flags"]
    assert sr.aggregate([bad, stale_row])["review"]["status_counts"] == {"pending": 1, "rejected_stale": 1}


def test_the_provisional_reading_is_compared_with_the_ruling_not_substituted_for_it() -> None:
    agree = row(1, ruling={})
    disagree = row(2, summary=NEGLIGIBLE, ruling={"forbidden": {"forbidden:0": "asserted"}})

    compared = sr.aggregate([agree, disagree])["provisional_vs_ruling"]

    assert compared == {"runs_compared": 2, "grade_differs": 1, "forbidden_differs": 1}
    assert (
        disagree["accuracy"]["grade"] == "incorrect" and disagree["accuracy"]["provisional"]["label"] == "provisional"
    )


def test_unknown_retries_stay_null_and_are_not_made_zero_by_review() -> None:
    result = row(1, ruling={})

    assert result["usage"]["retries"] is None


# --- the ruling file ----------------------------------------------------------------------------------------------


def test_the_latest_ruling_for_an_attempt_wins_and_the_history_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    first, second = make_ruling(aid(1), TEXT, seq=1), make_ruling(aid(1), TEXT, seq=2, true_cause="not_asserted")
    path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n")

    latest, history = review.load_rulings(path)

    assert [r["seq"] for r in history] == [1, 2] and latest[aid(1)]["true_cause"] == "not_asserted"


@pytest.mark.parametrize(
    "content",
    ["not json\n", "[]\n", '{"attempt_id": "short", "ruling_id": "x"}\n', '{"attempt_id": "' + "a" * 32 + '"}\n'],
)
def test_a_rulings_file_that_cannot_be_trusted_is_an_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "r.jsonl"
    path.write_text(content)

    with pytest.raises(review.RulingFileError):
        review.load_rulings(path)


def test_a_repeated_ruling_id_and_an_unreadable_file_are_errors(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    line = json.dumps(make_ruling(aid(1), TEXT)) + "\n"
    path.write_text(line + line)
    with pytest.raises(review.RulingFileError, match="repeats"):
        review.load_rulings(path)
    with pytest.raises(review.RulingFileError, match="unreadable"):
        review.load_rulings(tmp_path / "missing.jsonl")


def test_no_rulings_file_means_no_rulings() -> None:
    assert review.load_rulings(None) == ({}, [])


# --- evaluator-only -----------------------------------------------------------------------------------------------


def test_the_review_module_imports_nothing_from_the_runtime() -> None:
    source = Path(review.__file__).read_text()
    imported = {
        (node.module or "").split(".")[0] if isinstance(node, ast.ImportFrom) else alias.name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    assert not imported & {"app", "sqlalchemy", "fastapi", "httpx", "requests", "anthropic", "openai", "google"}


def test_no_runtime_module_imports_the_review_module_or_the_evaluator() -> None:
    app_dir = Path(review.__file__).resolve().parent.parent / "app"
    offenders = [
        str(path.relative_to(app_dir))
        for path in app_dir.rglob("*.py")
        if "evaluator" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


def test_a_good_attempt_fixture_still_scores_to_a_pending_review() -> None:
    start, end = good_attempt(1)

    row_ = sr.score_attempt(
        sr.Attempt(start["attempt_id"], start["scenario_id"], start["repeat"], "sw", 1, start, end, None), context()
    )

    assert row_["accuracy"]["grade"] == "needs-review" and row_["strictly_correct"] is None


def test_a_failed_run_with_an_agreeing_ruling_is_not_a_grade_disagreement() -> None:
    # The rules read this text as correct, the human agrees, and the failure alone makes the grade incorrect.
    failed = row(1, status="investigation_failed", ruling={})

    compared = sr.aggregate([failed])["provisional_vs_ruling"]

    assert failed["accuracy"]["grade"] == "incorrect" and failed["accuracy"]["provisional"]["grade"] == "correct"
    assert compared == {"runs_compared": 1, "grade_differs": 0, "forbidden_differs": 0}


def test_a_run_awaiting_a_ruling_publishes_no_correctness_verdict() -> None:
    pending = row(1)
    rejected = sr.score_attempt(
        sr.Attempt(
            aid(2),
            "checkout-500s",
            1,
            "sw",
            1,
            started(aid(2), "checkout-500s"),
            finished(aid(2), "checkout-500s", inv=investigation(TEXT)),
            None,
        ),
        context(make_ruling(aid(2), "an older text"), attempt_id=aid(2)),
    )

    assert pending["accuracy"]["review"]["status"] == "pending"
    assert rejected["accuracy"]["review"]["status"] == "rejected_stale"
    assert pending["strictly_correct"] is None and rejected["strictly_correct"] is None
    assert row(3, ruling={})["strictly_correct"] is True
    assert row(4, summary=NEGLIGIBLE, ruling={"forbidden": {"forbidden:0": "asserted"}})["strictly_correct"] is False
