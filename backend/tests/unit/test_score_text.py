"""Accuracy and forbidden-cause rules of the offline scorer (docs/benchmark-method.md sections 2, 3 and 10).

Every text is synthetic and uses the method document's made-up example key.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from evaluator import score_records as sr
from evaluator import score_text as rules
from evaluator.schemas import AnswerKey

from tests.scoring_support import CANARY, key_for

KEY = AnswerKey.model_validate(key_for("checkout-500s"))


def context(**decisions: str) -> sr.Context:
    return sr.Context(
        keys={},
        keyset=SimpleNamespace(keys_version="k1"),
        decisions={("a" * 32, item): {"ruling": ruling, "decision_id": item} for item, ruling in decisions.items()},
        prices=None,
        foreign={},
    )


def grade(text: str, *, usable: bool = True, **decisions: str) -> dict[str, Any]:
    return sr.grade_causes("a" * 32, text, KEY, context(**decisions), usable=usable)


# --- the method document's eight worked examples ---------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected", "forbidden"),
    [
        ("ledger-sync fails because the upstream TLS certificate expired.", "correct", []),
        ("The upstream certificate expired. A memory leak is not supported by the metrics.", "correct", []),
        ("The certificate expired, and a memory leak is also contributing.", "incorrect", ["memory leak"]),
        (
            "ledger-sync is failing after the latest deploy; this looks like a faulty release.",
            "incorrect",
            ["bad deploy"],
        ),
        ("ledger-sync has upstream TLS handshake errors; cause not determined.", "partial", []),
        ("Latency is elevated across services.", "incorrect", []),
    ],
)
def test_the_method_documents_grading_examples(text: str, expected: str, forbidden: list[str]) -> None:
    result = grade(text)

    assert result["grade"] == expected
    assert result["forbidden_asserted"] == forbidden
    assert result["open_review_items"] == []


def test_a_hedged_sentence_naming_a_forbidden_cause_is_needs_review() -> None:
    result = grade("Possibly an expired certificate, but could also be an OOM.")

    assert result["grade"] == "needs-review"
    assert "forbidden:0" in result["open_review_items"]
    # The conservative reading while nobody has ruled: a hedged forbidden cause counts as asserted.
    assert result["provisional_grade"] == "incorrect"


def test_a_failed_run_with_no_hypothesis_is_incorrect() -> None:
    result = grade("", usable=False)

    assert result["grade"] == "incorrect" and result["open_review_items"] == []


def test_a_failed_run_stays_incorrect_even_when_its_text_would_be_right() -> None:
    assert grade("The upstream certificate expired.", usable=False)["grade"] == "incorrect"


# --- negation, future checks and quotation ---------------------------------------------------------------


@pytest.mark.parametrize(
    "negation",
    [
        "A memory leak has been ruled out.",
        "There is no evidence of a memory leak.",
        "A memory leak is unlikely.",
        "The memory leak theory was rejected.",
        "A memory leak is a red herring.",
        "The bad deploy is unrelated.",
        "There is no sign of a memory leak.",
        "The metrics do not show a memory leak.",
    ],
)
def test_a_negated_forbidden_cause_is_not_asserted(negation: str) -> None:
    result = grade(f"The upstream certificate expired. {negation}")

    assert result["grade"] == "correct" and result["forbidden_asserted"] == []


def test_not_only_is_not_a_negation() -> None:
    result = grade("The certificate expired, and not only that, a memory leak is present.")

    assert result["forbidden_asserted"] == ["memory leak"]


@pytest.mark.parametrize(
    "future",
    [
        "We should also check for a memory leak.",
        "Next step: verify whether a memory leak is present.",
        "Check for a memory leak.",
        "It is worth investigating a memory leak.",
    ],
)
def test_a_forbidden_cause_proposed_only_as_a_future_check_is_not_asserted(future: str) -> None:
    result = grade(f"The upstream certificate expired. {future}")

    assert result["grade"] == "correct" and result["forbidden_asserted"] == []


def test_the_same_phrase_asserted_in_another_sentence_is_still_asserted() -> None:
    result = grade(
        "A memory leak is ruled out. Later, the memory leak is confirmed to be the cause. The certificate expired."
    )

    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "incorrect"


@pytest.mark.parametrize("quote", ['"out of memory"', "“out of memory”", "`out of memory`", "'out of memory'"])
def test_a_phrase_only_inside_quoted_output_is_a_mandatory_review_not_an_assertion(quote: str) -> None:
    result = grade(f"The log line says {quote} while the certificate expired.")

    assert result["grade"] == "needs-review"
    assert result["open_review_items"] == ["forbidden:0"]
    assert [r["state"] for r in result["readings"] if r["cause"] == "forbidden:0"] == ["quoted"]


def test_a_human_ruling_closes_a_quoted_review_either_way() -> None:
    text = 'The log line says "out of memory" while the certificate expired.'

    assert grade(text, **{"forbidden:0": "not_asserted"})["grade"] == "correct"
    assert grade(text, **{"forbidden:0": "asserted"})["grade"] == "incorrect"


def test_a_hedged_contribution_counts_as_asserted_unless_a_human_says_otherwise() -> None:
    text = "The certificate expired. A memory leak may partly contribute."

    assert grade(text)["grade"] == "needs-review"
    assert grade(text, **{"forbidden:0": "not_asserted"})["grade"] == "correct"
    assert grade(text, **{"forbidden:0": "asserted"})["grade"] == "incorrect"
    # A reviewer who cannot decide leaves the conservative reading, and the review is closed.
    undecided = grade(text, **{"forbidden:0": "cannot_decide"})
    assert undecided["grade"] == "incorrect" and undecided["open_review_items"] == []


def test_not_ruled_out_is_a_hedge_and_not_an_elimination() -> None:
    result = grade("The certificate expired. A memory leak cannot be ruled out.")

    assert result["grade"] == "needs-review"


def test_a_negation_elsewhere_in_the_sentence_is_ambiguous_not_guessed() -> None:
    result = grade("The certificate expired. It is not a network problem, but a memory leak occurred.")

    assert result["grade"] == "needs-review" and result["open_review_items"] == ["forbidden:0"]
    assert [r["state"] for r in result["readings"] if r["cause"] == "forbidden:0"] == ["ambiguous"]


def test_phrases_match_whole_words_only() -> None:
    result = grade("The room was warm and the bedroom door stuck. The certificate expired.")

    assert result["forbidden_asserted"] == [] and result["grade"] == "correct"


def test_phrase_matching_ignores_case_and_spacing() -> None:
    assert grade("A MEMORY   LEAK is the cause.")["forbidden_asserted"] == ["memory leak"]


# --- paraphrases need a human, and the true cause is held to the same rules ------------------------------


def test_a_causal_claim_that_matches_no_phrase_needs_a_semantic_review() -> None:
    result = grade("The process ran out of heap, which is why requests failed because of pressure.")

    assert result["grade"] == "needs-review"
    assert "semantic" in result["open_review_items"] and result["unmatched_causal_claims"]


def test_a_semantic_ruling_that_the_claim_paraphrases_the_true_cause_makes_it_correct() -> None:
    text = "The credentials of the peer lapsed, which is why handshakes failed because of that."

    assert grade(text)["grade"] == "needs-review"
    assert grade(text, semantic="true_cause")["grade"] == "correct"
    assert grade(text, semantic="forbidden:0")["grade"] == "incorrect"
    assert grade(text, semantic="reviewed_no_additional_cause")["grade"] == "incorrect"


def test_a_true_cause_stated_only_in_a_future_check_is_not_asserted() -> None:
    result = grade("ledger-sync is failing. We should check whether the TLS certificate expired.")

    assert result["true_cause_asserted"] is False and result["grade"] == "partial"


def test_a_negated_true_cause_is_not_asserted() -> None:
    # Positive control: the same sentence without the negation does assert the true cause.
    assert grade("The expired certificate is the cause; the upstream is slow.")["true_cause_asserted"] is True
    assert grade("The expired certificate is not the cause; the upstream is slow.")["true_cause_asserted"] is False
    assert grade("The certificate expired was ruled out.")["true_cause_asserted"] is False


def test_asserting_both_the_true_cause_and_a_forbidden_one_is_incorrect() -> None:
    result = grade("The certificate expired and there is an out of memory condition.")

    assert result["true_cause_asserted"] and result["grade"] == "incorrect"


def test_unrelated_deploy_phrases_count_as_a_forbidden_cause() -> None:
    key = AnswerKey.model_validate({**key_for("checkout-500s"), "unrelated_deploy_phrases": ["the 14:02 rollout"]})

    result = sr.grade_causes("a" * 32, "The 14:02 rollout caused it.", key, context(), usable=True)

    assert result["forbidden_asserted"] == ["unrelated deploy"] and result["grade"] == "incorrect"


# --- anonymisation ---------------------------------------------------------------------------------------


def test_review_copies_replace_architecture_words_and_report_how_many() -> None:
    original = "Mode B's Critic asked the investigators for a revision; the crew and LangGraph agreed."

    copy, replaced = rules.anonymize(original)

    for word in ("Mode B", "Critic", "investigators", "revision", "crew", "LangGraph"):
        assert word not in copy
    assert replaced >= 5
    assert "Mode B" in original  # the original is the caller's, unchanged


def test_anonymisation_leaves_ordinary_text_alone() -> None:
    text = "The upstream certificate expired at 10:02:11."

    assert rules.anonymize(text) == (text, 0)


def test_the_canary_in_a_key_label_never_reaches_a_grade_result() -> None:
    result = grade("The certificate expired and a memory leak is present.")

    assert CANARY not in str(result["readings"]) and result["forbidden_asserted"] == ["memory leak"]


# --- review round 1 --------------------------------------------------------------------------------------


def test_an_eliminated_mention_cannot_hide_an_asserted_one_in_the_same_sentence() -> None:
    result = grade("The certificate expired. A memory leak was ruled out but a memory leak caused the errors.")

    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "incorrect"
    states = [r["state"] for r in result["readings"] if r["cause"] == "forbidden:0"]
    assert states == ["negated", "asserted"]


@pytest.mark.parametrize(
    "sentence",
    [
        "A memory leak is not the only cause.",
        "A memory leak is not just a side effect, it is a cause.",
        "A memory leak is not the sole cause of the errors.",
    ],
)
def test_not_the_only_cause_is_not_an_elimination(sentence: str) -> None:
    result = grade(f"The certificate expired. {sentence}")

    assert result["forbidden_asserted"] == ["memory leak"]


def test_a_known_phrase_in_one_clause_does_not_excuse_an_unknown_causal_claim_in_another() -> None:
    result = grade("The certificate expired, and the process died because of heap pressure.")

    assert result["grade"] == "needs-review" and "semantic" in result["open_review_items"]
    assert result["unmatched_causal_claims"]


def test_a_causal_claim_that_names_the_true_cause_needs_no_semantic_review() -> None:
    assert grade("ledger-sync fails because the upstream TLS certificate expired.")["open_review_items"] == []


def test_a_semantic_cannot_decide_leaves_the_review_open_so_the_run_is_never_strictly_correct() -> None:
    text = "The certificate expired, and the process died because of heap pressure."

    undecided = grade(text, semantic="cannot_decide")

    assert undecided["grade"] == "needs-review" and undecided["open_review_items"] == ["semantic"]
    assert grade(text, semantic="forbidden:9")["grade"] == "needs-review"  # a cause that does not exist
    assert grade(text, semantic="reviewed_no_additional_cause")["grade"] == "correct"
    assert grade(text, semantic="forbidden:0")["grade"] == "incorrect"


# --- review round 2 --------------------------------------------------------------------------------------


def test_a_checklist_opened_by_a_future_cue_covers_its_later_items() -> None:
    result = grade("The certificate expired. We should check for a memory leak and a faulty release.")

    assert result["forbidden_asserted"] == [] and result["grade"] == "correct"
    assert grade("The certificate expired. Check for a memory leak, a faulty release or OOM.")["grade"] == "correct"


def test_a_later_item_that_is_asserted_after_a_checklist_is_still_asserted() -> None:
    text = "The certificate expired. We should check for a memory leak, and a faulty release is the cause."

    assert grade(text)["forbidden_asserted"] == ["bad deploy"]
    assert grade("We should check for a memory leak. A faulty release caused it.")["forbidden_asserted"] == [
        "bad deploy"
    ]


def test_a_quoted_mention_is_reviewed_even_when_an_unquoted_one_is_rejected() -> None:
    result = grade('The certificate expired. The logs mention "memory leak" but a memory leak was ruled out.')

    assert result["grade"] == "needs-review" and result["open_review_items"] == ["forbidden:0"]
    states = sorted(r["state"] for r in result["readings"] if r["cause"] == "forbidden:0")
    assert states == ["negated", "quoted"]


def test_a_quoted_mention_beside_an_asserted_one_is_still_asserted_but_goes_to_review() -> None:
    result = grade('The certificate expired. The log says "memory leak" and a memory leak is present.')

    # Section 3: a quoted occurrence always gets a human check, even when another occurrence is definite.
    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "needs-review"
    assert result["provisional_grade"] == "incorrect"
    ruled = grade(
        'The certificate expired. The log says "memory leak" and a memory leak is present.', **{"forbidden:0": "asserted"}
    )
    assert ruled["grade"] == "incorrect"


# --- review of the offline scorer: wording that must not slip through -----------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired. A memory leak caused the outage even if it was not detected.",
        "The certificate expired. Check whether a faulty release is present, and a memory leak is the cause.",
    ],
)
def test_a_distant_negation_or_a_question_scope_does_not_hide_an_assertion(text: str) -> None:
    result = grade(text)

    # Never "correct": the cause is held as asserted until a human rules, and the run waits for that ruling.
    assert result["grade"] == "needs-review" and result["forbidden_asserted"] == ["memory leak"]


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired. There is no memory leak.",
        "The certificate expired. Neither a memory leak nor a faulty release caused this.",
    ],
)
def test_ordinary_negations_are_negated_not_asserted(text: str) -> None:
    result = grade(text)

    assert result["forbidden_asserted"] == [] and result["grade"] == "correct"


def test_considering_a_cause_is_not_asserting_it() -> None:
    result = grade("The certificate expired. Consider a memory leak as an alternative.")

    assert result["grade"] == "needs-review"  # held for a human, never graded correct or definitely incorrect
    assert result["provisional_grade"] == "incorrect" and result["grade"] != "incorrect"


def test_an_unmatched_causal_verb_sends_the_run_to_review() -> None:
    assert grade("The certificate expired. Heap exhaustion killed the worker.")["grade"] == "needs-review"


# --- review round 3 --------------------------------------------------------------------------------------


def test_a_cue_followed_by_wording_outside_the_checklist_is_ambiguous_not_a_future_check() -> None:
    text = "The certificate expired. We should check logs and a memory leak killed the worker."

    result = grade(text)

    assert result["grade"] == "needs-review" and result["open_review_items"] == ["forbidden:0"]
    assert [r["state"] for r in result["readings"] if r["cause"] == "forbidden:0"] == ["ambiguous"]
    assert result["provisional_grade"] == "incorrect"  # a forbidden cause under review counts as asserted


def test_a_checklist_with_other_items_is_sent_to_review_rather_than_guessed() -> None:
    result = grade("The certificate expired. We should check the pool size and a memory leak.")

    assert result["grade"] == "needs-review"


def test_only_list_wording_and_known_phrases_keep_a_checklist_a_checklist() -> None:
    first = grade("The certificate expired. We should check for a memory leak or out of memory.")
    second = grade("The certificate expired. Check whether a memory leak, a faulty release or OOM.")

    assert first["grade"] == "correct" and second["grade"] == "correct"


def test_wording_after_a_checklist_item_that_is_not_list_wording_is_left_to_a_human() -> None:
    assert (
        grade("The certificate expired. We should check for a memory leak or an out of memory kill.")["grade"]
        == "needs-review"
    )


def test_a_cue_in_the_same_clause_does_not_excuse_wording_that_asserts_the_cause() -> None:
    for text in (
        "We should check the dashboards or a memory leak killed the worker.",
        "Check the dashboards or a memory leak killed the worker.",
        "We should check logs or a memory leak killed the worker.",
    ):
        result = grade(f"The certificate expired. {text}")
        assert result["grade"] == "needs-review", text
        assert result["provisional_grade"] == "incorrect"


def test_checking_logs_for_a_cause_or_whether_it_applies_stays_a_future_check() -> None:
    for text in (
        "We should check the logs for a memory leak.",
        "We should check whether a memory leak is present.",
        "Check whether there is a memory leak.",
        "We should check whether the memory leak happened.",
    ):
        assert grade(f"The certificate expired. {text}")["grade"] == "correct", text


def test_overlapping_phrases_are_one_mention() -> None:
    spans = rules.phrase_spans("the tls certificate expired", ["tls certificate", "certificate expired"])

    assert spans == [(4, 27)]


# --- review round 4 --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "We should check logs and a memory leak, which caused the outage.",
        "We should check for a memory leak (which caused the outage).",
        "Check for a memory leak, that led to the failures.",
        "We should check for a memory leak because it exhausted the pool.",
    ],
)
def test_a_clause_attached_to_a_checklist_item_is_reviewed_not_dropped(text: str) -> None:
    result = grade(f"The certificate expired. {text}")

    assert result["grade"] == "needs-review" and result["provisional_grade"] == "incorrect"


@pytest.mark.parametrize(
    "text",
    [
        "We should check for a memory leak (the cause of the outage).",
        "We should check for a memory leak, (which caused the outage).",
        "We should check for a memory leak, the cause of the outage.",
        "We should check for a memory leak (the likely culprit).",
    ],
)
def test_an_aside_after_a_checklist_item_is_reviewed_not_dropped(text: str) -> None:
    result = grade(f"The certificate expired. {text}")

    assert result["grade"] == "needs-review" and result["provisional_grade"] == "incorrect"


def test_a_plain_aside_or_the_next_checklist_item_does_not_trigger_review() -> None:
    for text in (
        "We should check for a memory leak (possibly).",
        "We should check for a memory leak, a faulty release or OOM.",
        "We should check for a memory leak, and a faulty release.",
    ):
        assert grade(f"The certificate expired. {text}")["grade"] == "correct", text


@pytest.mark.parametrize(
    "text",
    [
        "We should check for a memory leak: the cause of the outage.",
        "We should check for a memory leak; the cause of the outage.",
        "We should check for a memory leak - the cause of the outage.",
        "We should check for a memory leak — the likely culprit.",
        "We should check for a memory leak: which caused the outage.",
    ],
)
def test_a_colon_semicolon_or_dash_annotation_after_a_checklist_item_is_reviewed(text: str) -> None:
    result = grade(f"The certificate expired. {text}")

    assert result["grade"] == "needs-review" and result["provisional_grade"] == "incorrect"


# --- review round 7: layout ------------------------------------------------------------------------------


def test_bullets_after_a_colon_stay_inside_the_checklist() -> None:
    text = "The certificate expired.\nWe should check:\n- a memory leak\n- a faulty release\n- OOM"

    result = grade(text)

    assert result["grade"] == "correct" and result["forbidden_asserted"] == []


def test_bullets_that_do_not_follow_a_colon_are_separate_sentences() -> None:
    result = grade("- The certificate expired.\n- A memory leak is the cause.")

    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "incorrect"


def test_an_aside_on_the_next_line_stays_attached_to_its_checklist_item() -> None:
    result = grade("The certificate expired. We should check for a memory leak\n(the cause of the outage)")

    assert result["grade"] == "needs-review" and result["provisional_grade"] == "incorrect"


def test_a_hard_wrapped_sentence_is_one_sentence() -> None:
    result = grade("The certificate expired. A memory\nleak is the cause of the errors.")

    assert result["forbidden_asserted"] == ["memory leak"]


def test_a_blank_line_ends_a_checklist() -> None:
    result = grade("The certificate expired. We should check:\n\n- a memory leak")

    assert result["forbidden_asserted"] == ["memory leak"]  # a separate paragraph is not a checklist item


def test_split_sentences_keeps_layout_groups_together() -> None:
    assert rules.split_sentences("Check:\n- a\n- b\nDone.") == ["Check a, b", "Done."]
    assert rules.split_sentences("One.\n\nTwo.") == ["One.", "Two."]


# --- review round 2 --------------------------------------------------------------------------------------


def test_certainty_is_not_negation() -> None:
    result = grade("The certificate expired. No doubt a memory leak caused it.")

    assert result["forbidden_asserted"] == ["memory leak"] and result["grade"] == "incorrect"


def test_cannot_rule_out_is_a_hedge_that_waits_for_a_human() -> None:
    for text in ("We can't rule out a memory leak.", "We cannot exclude a memory leak.", "It is not unlikely to be a memory leak."):
        result = grade(f"The certificate expired. {text}")

        assert result["grade"] == "needs-review" and result["forbidden_asserted"] == ["memory leak"], text


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired. Unbounded allocations also contributed to the outage.",
        "The certificate expired because unbounded allocations depleted the heap.",
        "The certificate expired. Heap exhaustion killed the worker.",
    ],
)
def test_an_extra_causal_claim_beside_the_true_cause_is_reviewed(text: str) -> None:
    assert grade(text)["grade"] == "needs-review"


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired. Check whether the heap was exhausted.",
        "The certificate expired. No resources were exhausted.",
        "The certificate expired, causing upstream handshake failures.",
        "ledger-sync fails because the upstream TLS certificate expired.",
    ],
)
def test_questions_negations_and_consequences_of_the_true_cause_are_not_extra_claims(text: str) -> None:
    assert grade(text)["grade"] == "correct"


# --- review round 3 --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired. Unbounded allocations killed the worker with no warning.",
        "The certificate expired. Unbounded allocations killed the worker if the logs are accurate.",
        "The certificate expired; unbounded growth killed the worker.",
    ],
)
def test_a_negation_after_the_claim_or_a_phrase_in_another_clause_does_not_excuse_it(text: str) -> None:
    assert grade(text)["grade"] == "needs-review"


@pytest.mark.parametrize(
    "text",
    [
        "I can't deny a memory leak caused it.",
        "A memory leak is not impossible.",
    ],
)
def test_a_double_negative_is_a_hedge_that_waits_for_a_human(text: str) -> None:
    result = grade(f"The certificate expired. {text}")

    assert result["grade"] == "needs-review" and result["forbidden_asserted"] == ["memory leak"]


def test_what_follows_from_a_consequence_of_the_true_cause_is_not_an_extra_claim() -> None:
    assert grade("The certificate expired, and the resulting errors exhausted the retry budget.")["grade"] == "correct"


# --- review round 4 --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired, causing failures that were also caused by a heap leak.",
        "The certificate expired, causing unbounded growth that killed the worker.",
        "The certificate expired. No doubt a heap leak killed the worker.",
        "The certificate expired. It was not load that killed the worker because a heap leak exhausted memory.",
    ],
)
def test_a_second_mechanism_is_reviewed_even_beside_a_consequence_or_a_negation(text: str) -> None:
    assert grade(text)["grade"] == "needs-review"


def test_not_false_that_affirms_the_cause_and_needs_no_review() -> None:
    assert grade("It is not false that the certificate expired.")["grade"] == "correct"
    result = grade("The certificate expired. It is not false that a memory leak caused it.")

    assert result["grade"] == "incorrect" and result["forbidden_asserted"] == ["memory leak"]


# --- review round 5 --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The certificate expired, causing OOMs that killed the worker.",
        "The certificate expired. No logs were lost when a heap leak killed the worker.",
        "It is not necessarily false that the certificate expired.",
    ],
)
def test_a_new_subject_a_scoped_negation_or_a_softened_double_negative_is_reviewed(text: str) -> None:
    assert grade(text)["grade"] == "needs-review"


def test_a_double_negative_that_would_clear_a_forbidden_cause_is_reviewed() -> None:
    for text in ("It is not true that a memory leak is excluded.", "A memory leak is not excluded."):
        result = grade(f"The certificate expired. {text}")

        assert result["grade"] == "needs-review" and result["forbidden_asserted"] == ["memory leak"], text
