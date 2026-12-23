"""Citation integrity of the offline scorer (docs/benchmark-method.md section 4): references are checked against
the evidence blocks in the captured request context of counted calls, and nothing else counts as delivered."""

from types import SimpleNamespace
from typing import Any

import pytest
from evaluator import score_citations as cites
from evaluator import score_records as sr

from tests.scoring_support import (
    ALL_BLOCKS,
    DEPLOY_BLOCK,
    LOG_BLOCK,
    LOG_BLOCK_ISO,
    METRIC_BLOCK,
    RUNBOOK_BLOCK,
    aid,
    finished,
    investigation,
    model_call,
    started,
)


def attempt(
    n: int = 1, *, blocks: list[str] | None = None, calls: list[dict[str, Any]] | None = None, tool_output: Any = None
) -> sr.Attempt:
    inv = investigation("x", blocks=blocks, calls=calls)
    if tool_output is not None:
        inv["tool_calls"] = [{"id": "t", "name": "query_logs", "output": tool_output}]
    fin = finished(aid(n), "checkout-500s", inv=inv)
    return sr.Attempt(aid(n), "checkout-500s", 1, "sw", 1, started(aid(n), "checkout-500s"), fin, None)


def context(foreign: dict[str, list[cites.Block]] | None = None, **decisions: str) -> sr.Context:
    return sr.Context(
        keys={},
        keyset=SimpleNamespace(keys_version="k1"),
        decisions={(aid(1), item): {"ruling": ruling} for item, ruling in decisions.items()},
        prices=None,
        foreign=foreign or {},
    )


def score(text: str, at: sr.Attempt | None = None, ctx: sr.Context | None = None) -> dict[str, Any]:
    return sr.score_citations(at or attempt(), text, ctx or context())


# --- the method document's five worked examples ----------------------------------------------------------


def test_references_that_resolve_to_delivered_blocks_pass() -> None:
    result = score(
        "The upstream certificate expired (log at 10:02:11 'handshake failed: certificate has expired'; "
        "runbook TLS renewal lines 15-20)."
    )

    assert result["result"] == "pass"
    assert (result["refs_total"], result["refs_resolved"], result["refs_unresolved"]) == (2, 2, 0)


def test_a_deploy_that_was_never_delivered_fails_the_run() -> None:
    result = score("See the log at 10:02:11 and deploy ffff000.")

    assert result["result"] == "fail" and result["refs_unresolved"] == 1
    assert [r["kind"] for r in result["refs"] if r["status"] == "unresolved"] == ["deploy"]


def test_a_log_timestamp_nobody_was_sent_fails() -> None:
    result = score("The log at 10:07:45 'certificate expired' shows it.")

    assert result["result"] == "fail"


def test_a_runbook_range_outside_the_delivered_lines_fails() -> None:
    result = score("See the runbook TLS renewal lines 40-50.")

    assert result["result"] == "fail"


def test_zero_references_is_none_and_never_a_pass() -> None:
    result = score("ledger-sync is failing because of expired credentials upstream.")

    assert result["result"] == "none" and result["refs_total"] == 0


# --- delivery is read from the captured context, and from nothing else ---------------------------------------


def test_evidence_in_stored_tool_output_but_not_in_a_counted_request_is_not_delivered() -> None:
    at = attempt(blocks=[LOG_BLOCK], tool_output={"deploys": [{"sha": "deadbee1", "message": "x"}]})

    result = score("Deploy deadbee1 was the change.", at)

    assert result["result"] == "fail"
    assert result["refs"][0]["reason"].startswith("stored_not_delivered")


def test_stored_hypothesis_citation_links_do_not_deliver_anything() -> None:
    at = attempt(blocks=[])
    at.finished["investigation"]["hypotheses"][0]["citations"] = ["ev1", "ev2"]  # type: ignore[index]
    at.finished["investigation"]["delivered_evidence_ids"] = ["ev1", "ev2"]  # type: ignore[index]

    result = score("The log at 10:02:11 shows the failure.", at)

    assert result["result"] == "fail"


def test_a_context_that_was_recorded_for_an_uncounted_call_is_not_delivery() -> None:
    calls = [model_call(1), model_call(2, [LOG_BLOCK], counted=False, outcome="preflight_error")]

    result = score("The log at 10:02:11 shows the failure.", attempt(calls=calls))

    assert result["result"] == "fail"


def test_evidence_delivered_to_a_different_attempt_does_not_resolve_and_is_named_foreign() -> None:
    other = attempt(2, blocks=[DEPLOY_BLOCK])
    foreign = {aid(2): sr.attempt_blocks(other).blocks}
    mine = attempt(1, blocks=[LOG_BLOCK])

    result = score("Deploy a1b2c3d4 changed the bundle.", mine, context(foreign))

    assert result["result"] == "fail"
    assert result["refs"][0]["reason"].startswith("foreign_attempt")


def test_a_missing_captured_context_makes_the_result_unavailable_not_a_failure() -> None:
    calls = [model_call(1), model_call(2, context=False)]

    result = score("The log at 10:02:11 shows the failure.", attempt(calls=calls))

    assert result["result"] == "unavailable" and result["refs"][0]["status"] == "unverifiable"


def test_only_tool_messages_that_carry_an_evidence_block_are_delivered() -> None:
    calls = [
        model_call(1, ["Tool error: not found", "This action has been queued for human approval"]),
        model_call(2, []),
    ]
    delivery = cites.delivered_blocks(calls)

    assert delivery.blocks == [] and delivery.verifiable


def test_the_same_block_seen_in_several_requests_is_counted_once() -> None:
    delivery = cites.delivered_blocks([model_call(1, [LOG_BLOCK]), model_call(2, [LOG_BLOCK])])

    assert len(delivery.blocks) == 1


def test_a_run_with_no_hypothesis_has_no_citation_result() -> None:
    assert score("")["result"] == "not-applicable"


# --- omitted fields ------------------------------------------------------------------------------------------


def test_a_message_only_log_reference_is_resolved_weak() -> None:
    result = score("The log says 'handshake failed: certificate has expired'.")

    assert (
        [r["status"] for r in result["refs"]] == ["resolved-weak"]
        and result["refs_weak"] == 1
        and result["result"] == "pass"
    )


def test_a_timestamp_only_log_reference_is_resolved_weak() -> None:
    result = score("The log entry at 10:02:11 is the first failure.")

    assert [r["status"] for r in result["refs"]] == ["resolved-weak"]


def test_a_title_only_runbook_reference_is_resolved_weak() -> None:
    result = score("The runbook 'TLS renewal' describes the fix.")

    assert [r["status"] for r in result["refs"]] == ["resolved-weak"]


def test_a_metric_without_a_window_is_resolved_weak_and_with_a_wrong_value_is_not() -> None:
    assert [r["status"] for r in score("The metric handshake_errors reached 5.0.")["refs"]] == ["resolved-weak"]
    assert score("The metric handshake_errors reached 9.0.")["result"] == "fail"


def test_a_metric_window_has_to_be_covered_by_the_delivered_block() -> None:
    assert score("handshake_errors between 10:00 and 10:10 reached 5.0")["result"] == "pass"
    assert score("handshake_errors between 09:00 and 10:10 rose to 5.0")["result"] == "fail"


def test_a_percentage_metric_value_goes_to_review_rather_than_being_guessed() -> None:
    result = score("The metric handshake_errors reached 50%.")

    assert result["result"] == "needs-review" and result["refs_pending_review"] == 1


def test_a_line_only_runbook_reference_resolves_only_when_exactly_one_block_holds_the_lines() -> None:
    assert score("See the runbook lines 15-20.")["result"] == "pass"
    second = "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Rotation  LINES: 10-40\n  text"
    two = attempt(blocks=[RUNBOOK_BLOCK, second])

    result = score("See the runbook lines 15-20.", two)

    assert result["refs"][0]["status"] == "unresolved-ambiguous" and result["refs_unresolved_ambiguous"] == 1
    assert result["result"] == "fail"


def test_an_ambiguous_reference_is_never_auto_resolved_and_a_reviewer_can_settle_it() -> None:
    second = "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Rotation  LINES: 10-40\n  text"
    two = attempt(blocks=[RUNBOOK_BLOCK, second])
    ref_id = score("See the runbook lines 15-20.", two)["refs"][0]["ref_id"]

    resolved = score("See the runbook lines 15-20.", two, context(**{ref_id: "resolved"}))
    refused = score("See the runbook lines 15-20.", two, context(**{ref_id: "unresolved"}))

    assert resolved["result"] == "pass" and resolved["refs"][0]["status"] == "resolved-reviewed"
    assert refused["result"] == "fail" and refused["refs"][0]["status"] == "unresolved-reviewed"


def test_a_title_that_was_not_delivered_is_not_rescued_by_matching_lines() -> None:
    result = score("See the runbook Rotation guide lines 15-20.")

    assert result["result"] == "fail"


def test_an_evidence_id_reference_goes_to_review_because_the_context_has_no_such_ids() -> None:
    result = score("Evidence 3f2b8c1e-9a4d-4e6b-8f1a-2c3d4e5f6a7b shows it.")

    assert result["result"] == "needs-review" and result["unclassified"][0]["status"] == "pending"


def test_an_unrecognised_citation_form_goes_to_review() -> None:
    result = score("As the runbook notes, rotate the bundle.")

    assert result["result"] == "needs-review"


def test_a_reviewer_can_settle_an_unclassified_reference_and_a_zero_count_is_still_not_a_pass() -> None:
    first = score("As the runbook notes, rotate the bundle.")
    item = first["unclassified"][0]["ref_id"]

    ok = score("As the runbook notes, rotate the bundle.", ctx=context(**{item: "resolved"}))
    bad = score("As the runbook notes, rotate the bundle.", ctx=context(**{item: "unresolved"}))

    assert ok["result"] == "pass" and ok["refs_total"] == 1
    assert bad["result"] == "fail"


# --- deploys, timestamps and the delivered form ------------------------------------------------------------


def test_a_sha_resolves_when_it_is_the_delivered_form_or_a_prefix_of_it() -> None:
    assert score("Deploy a1b2c3d4 changed it.")["result"] == "pass"
    assert score("Deploy a1b2c3d changed it.")["result"] == "pass"


def test_a_sha_longer_than_what_was_delivered_does_not_resolve() -> None:
    assert score("Deploy a1b2c3d4e5f6a7b8 changed it.")["result"] == "fail"


def test_an_english_word_made_of_hex_letters_is_not_a_deploy_reference() -> None:
    assert score("The service was defaced and decaded.")["result"] == "none"


def test_timestamps_match_exactly_on_the_fields_given() -> None:
    iso = attempt(blocks=[LOG_BLOCK_ISO])

    assert score("The log at 2026-12-20T10:02:11Z says 'upstream handshake failed'.", iso)["result"] == "pass"
    assert score("The log at 10:02:11 says 'upstream handshake failed'.", iso)["result"] == "pass"
    assert (
        score("The log at 2026-12-20T10:02:11.123456+00:00 says 'upstream handshake failed'.", iso)["result"] == "pass"
    )
    assert score("The log at 2026-12-20T10:02:11.999+00:00 says 'upstream handshake failed'.", iso)["result"] == "fail"
    assert score("The log at 2026-12-21T10:02:11Z says 'upstream handshake failed'.", iso)["result"] == "fail"
    assert score("The log at 2026-12-20T11:02:11+01:00 says 'upstream handshake failed'.", iso)["result"] == "pass"


def test_the_message_has_to_be_in_the_entry_with_that_timestamp() -> None:
    assert score("The log at 10:02:11 says 'connection refused'.")["result"] == "fail"


def test_a_real_looking_runbook_block_with_several_documents_is_split_per_document() -> None:
    text = (
        "TYPE: runbook\nQUERY: q\nRESULTS: 2\nDATA:\n\n"
        "  DOCUMENT: One  LINES: 1-10\n  a\n\n  DOCUMENT: Two  LINES: 20-30\n  b"
    )
    blocks = cites.parse_block(text, "b1")

    assert [(b.title, b.start, b.end) for b in blocks] == [("one", 1, 10), ("two", 20, 30)]
    assert score("The runbook 'Two' lines 22-25 apply.", attempt(blocks=[text]))["result"] == "pass"
    assert score("The runbook 'Two' lines 2-5 apply.", attempt(blocks=[text]))["result"] == "fail"


def test_all_four_kinds_of_block_parse() -> None:
    kinds = [b.kind for text in ALL_BLOCKS for b in cites.parse_block(text, "b")]

    assert kinds == ["log", "metric", "deploy", "runbook"]


@pytest.mark.parametrize("kind", ["service_status", "raw"])
def test_other_block_types_are_not_something_a_reference_can_cite(kind: str) -> None:
    assert cites.parse_block(f"TYPE: {kind}\nSERVICE: s\nSTATUS: ok", "b") == []


def test_the_citation_review_candidate_set_is_every_delivered_block_of_the_kind() -> None:
    delivery = cites.delivered_blocks([model_call(1, [LOG_BLOCK, LOG_BLOCK_ISO, DEPLOY_BLOCK])])
    ref = cites.Ref("log", "x", "s", {"stamp": None, "message": "m"})

    assert [b.kind for b in cites.candidate_set(ref, delivery.blocks)] == ["log", "log"]
    assert len(cites.candidate_set(cites.Unclassified("s", "r"), delivery.blocks)) == 3


def test_a_metric_block_is_only_matched_by_its_own_name() -> None:
    assert score("The metric other_rate reached 5.0.")["result"] in ("fail", "none")
    assert score("The metric other_rate between 10:00 and 10:10 reached 5.0.")["result"] == "fail"


def test_delivered_blocks_ignore_non_tool_messages_that_look_like_evidence() -> None:
    call = model_call(1)
    call["context_sent"]["messages"].append({"role": "user", "content": LOG_BLOCK})
    call["context_sent"]["messages"].append({"role": "assistant", "content": METRIC_BLOCK})

    assert cites.delivered_blocks([call]).blocks == []


# --- review round 1 --------------------------------------------------------------------------------------


def test_an_all_letter_sha_after_a_deploy_cue_is_a_reference_and_fails_when_not_delivered() -> None:
    result = score("The log at 10:02:11 'handshake failed: certificate has expired' and deploy fffffff.")

    assert result["result"] == "fail"
    assert [r["kind"] for r in result["refs"] if r["status"] == "unresolved"] == ["deploy"]


def test_an_all_letter_hex_word_with_no_deploy_cue_is_still_ignored() -> None:
    assert score("The service was defaced and decaded.")["result"] == "none"


def test_an_invented_metric_beside_a_valid_log_reference_fails_the_run() -> None:
    result = score("The log at 10:02:11 'handshake failed: certificate has expired'; imaginary_rate was 999.")

    assert result["result"] == "fail"
    assert [r["text"] for r in result["refs"] if r["status"] == "unresolved"] == ["imaginary_rate"]


def test_a_delivered_value_is_never_rounded_to_the_citations_precision() -> None:
    delivered = METRIC_BLOCK.replace("5.0000", "3.4000").replace("0.0000  MAX: 3.4000", "0.0000  MAX: 3.4000")
    at = attempt(blocks=[delivered])

    assert score("handshake_errors was 3", at)["result"] == "fail"
    assert score("handshake_errors was 3.4", at)["result"] == "pass"
    assert score("handshake_errors was 3.40", at)["result"] == "pass"
    assert score("handshake_errors was 3.5", at)["result"] == "fail"
    assert score("handshake_errors reached 5")["result"] == "pass"  # 5 equals the printed 5.0000 exactly


def test_prose_next_to_the_word_metric_is_not_taken_for_a_metric_name() -> None:
    result = score("The handshake_errors metric was 5.")

    assert [r["text"] for r in result["refs"]] == ["handshake_errors"] and result["result"] == "pass"


def test_tool_names_are_not_metrics() -> None:
    assert score("I called query_logs and the rate was 5.")["result"] == "none"


# --- review round 2 --------------------------------------------------------------------------------------

FIELD_LOG = (
    "TYPE: log\nSERVICE: payments-service\nCOUNT: 2\nDATA:\n"
    "  [10:02:11] ERROR: charge failed provider_status=401\n"
    "  [10:03:12] ERROR: retry gave up provider_status=401"
)


def test_a_log_field_in_a_delivered_block_is_not_mistaken_for_a_metric() -> None:
    at = attempt(blocks=[FIELD_LOG])

    assert score("The log at 10:02:11 shows provider_status=401.", at)["result"] == "pass"
    assert score("The log at 10:02:11 says 'charge failed provider_status=401'.", at)["result"] == "pass"
    assert score("provider_status was 401 in the logs, see 10:02:11.", at)["result"] == "pass"


def test_a_made_up_snake_case_name_is_still_a_metric_that_fails() -> None:
    at = attempt(blocks=[FIELD_LOG])

    assert score("The log at 10:02:11 shows invented_status=401.", at)["result"] == "fail"


def test_each_quoted_fragment_is_bound_to_its_own_timestamp() -> None:
    at = attempt(blocks=[FIELD_LOG])
    good = "The log at 10:02:11 'charge failed' and the log at 10:03:12 'retry gave up'."
    swapped = "The log at 10:02:11 'retry gave up' and the log at 10:03:12 'charge failed'."
    invented = "The log at 10:02:11 'charge failed' and the log at 10:03:12 'card was stolen'."

    assert score(good, at)["result"] == "pass"
    assert score(swapped, at)["result"] == "fail"
    assert score(invented, at)["result"] == "fail"


def test_one_fragment_with_two_timestamps_is_ambiguous_and_goes_to_review() -> None:
    at = attempt(blocks=[FIELD_LOG])

    result = score("The log at 10:02:11 and at 10:03:12 says 'card was stolen'.", at)

    assert result["result"] == "needs-review" and result["unclassified"][0]["status"] == "pending"
    assert all(r["status"] == "resolved-weak" for r in result["refs"])  # the stamps stand alone


def test_two_fragments_on_one_timestamp_must_both_resolve() -> None:
    at = attempt(blocks=[FIELD_LOG])

    assert score("The log at 10:02:11 says 'charge failed' and 'card was stolen'.", at)["result"] == "fail"
    assert score("The log at 10:02:11 says 'charge failed' and 'provider_status=401'.", at)["result"] == "pass"


# --- review round 3 --------------------------------------------------------------------------------------


def test_a_name_explicitly_called_a_metric_is_one_even_if_a_log_field_has_the_same_name() -> None:
    at = attempt(blocks=[FIELD_LOG])

    result = score("The log at 10:02:11 is the failure; metric provider_status was 999.", at)

    assert result["result"] == "fail"
    assert [r["text"] for r in result["refs"] if r["status"] == "unresolved"] == ["provider_status"]
    assert score("The log at 10:02:11 is the failure; the provider_status metric was 999.", at)["result"] == "fail"


def test_a_quoted_runbook_title_is_not_a_log_fragment() -> None:
    sentence = (
        "The log at 10:02:11 'handshake failed: certificate has expired' matches runbook 'TLS renewal' lines 15-20."
    )

    result = score(sentence)

    assert result["result"] == "pass" and sorted(r["kind"] for r in result["refs"]) == ["log", "runbook"]
    log = next(r for r in result["refs"] if r["kind"] == "log")
    assert log["status"] == "resolved"


def test_a_quoted_title_that_is_not_delivered_still_fails_as_a_runbook_not_as_a_log() -> None:
    result = score("The log at 10:02:11 'handshake failed' matches runbook 'Rotation guide' lines 15-20.")

    assert result["result"] == "fail"
    assert [r["kind"] for r in result["refs"] if r["status"] == "unresolved"] == ["runbook"]


# --- review round 4 --------------------------------------------------------------------------------------


def test_a_fabricated_log_fragment_that_reads_like_the_runbook_title_is_still_checked_as_a_log_fragment() -> None:
    result = score("The log at 10:02:11 'TLS renewal' matches runbook 'TLS renewal' lines 15-20.")

    assert result["result"] == "fail"
    assert [r["kind"] for r in result["refs"] if r["status"] == "unresolved"] == ["log"]


def test_a_second_runbook_in_the_same_sentence_is_extracted_and_checked() -> None:
    both = "See runbook 'TLS renewal' lines 15-20 and runbook 'Rotation guide' lines 15-20."

    result = score(both)

    assert [r["status"] for r in result["refs"]] == ["resolved", "unresolved"] and result["result"] == "fail"


SECOND_RUNBOOK = "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Rotation guide  LINES: 10-40\n  text"


@pytest.mark.parametrize(
    "sentence",
    [
        "See runbook 'TLS renewal' lines 15-20 and runbook 'Rotation guide' lines 15-20.",
        "See 'TLS renewal' runbook lines 15-20 and the 'Rotation guide' runbook lines 15-20.",
        "See lines 15-20 of the TLS renewal runbook and lines 15-20 of the Rotation guide runbook.",
        "See runbook TLS renewal lines 15-20, and runbook Rotation guide lines 15-20.",
    ],
)
def test_two_complete_runbook_references_in_one_sentence_each_keep_their_own_title_and_lines(sentence: str) -> None:
    at = attempt(blocks=[RUNBOOK_BLOCK, SECOND_RUNBOOK])

    result = score(sentence, at)

    assert [r["status"] for r in result["refs"]] == ["resolved", "resolved"] and result["result"] == "pass"
    assert result["unclassified"] == []


def test_the_second_of_two_complete_references_is_not_rescued_by_the_first() -> None:
    at = attempt(blocks=[RUNBOOK_BLOCK, SECOND_RUNBOOK])

    result = score("See lines 15-20 of the TLS renewal runbook and lines 90-95 of the Rotation guide runbook.", at)

    assert [r["status"] for r in result["refs"]] == ["resolved", "unresolved"] and result["result"] == "fail"


def test_a_mention_or_range_no_complete_reference_accounts_for_goes_to_review() -> None:
    result = score("See runbook 'TLS renewal' lines 15-20 and the runbook says to rotate.")

    assert any("could not be tied" in u["reason"] for u in result["unclassified"])
    assert result["result"] == "needs-review"


def test_two_line_ranges_for_one_runbook_are_each_checked() -> None:
    result = score("See runbook 'TLS renewal' lines 15-20 and lines 40-50.")

    assert sorted(r["status"] for r in result["refs"]) == ["resolved", "unresolved"] and result["result"] == "fail"


def test_a_range_left_over_is_tied_to_the_nearest_preceding_title_and_flagged_as_a_guess() -> None:
    at = attempt(blocks=[RUNBOOK_BLOCK, SECOND_RUNBOOK])

    result = score("See runbook 'TLS renewal' lines 15-20, runbook 'Rotation guide' lines 15-20 and lines 35-38.", at)

    # 35-38 is inside Rotation guide (10-40) and outside TLS renewal (12-30): it went to the nearer title
    assert [r["status"] for r in result["refs"]] == ["resolved", "resolved", "resolved"]
    assert any("could not be tied" in u["reason"] for u in result["unclassified"])
    assert result["result"] == "needs-review"


# --- review round 6 --------------------------------------------------------------------------------------


def test_an_invented_runbook_title_with_an_abbreviated_range_is_not_a_line_only_reference() -> None:
    result = score("See runbook Imaginary L15-20 for the fix.")

    assert result["result"] == "fail"
    assert [(r["text"], r["status"]) for r in result["refs"]] == [("imaginary", "unresolved")]


@pytest.mark.parametrize(
    "sentence",
    [
        "See runbook TLS renewal and runbook Imaginary.",
        "See runbook TLS renewal L15-20 and runbook Imaginary L15-20.",
        "See the runbook TLS renewal and the runbook Rotation.",
    ],
)
def test_a_second_unrecognised_named_reference_cannot_ride_on_the_first(sentence: str) -> None:
    result = score(sentence)

    assert result["result"] in ("fail", "needs-review")
    assert result["result"] != "pass"


def test_a_verb_after_the_word_runbook_is_not_a_title() -> None:
    result = score("The runbook says lines 15-20 apply.")

    assert result["result"] == "pass" and [r["status"] for r in result["refs"]] == ["resolved"]


def test_abbreviated_ranges_resolve_like_full_ones() -> None:
    assert score("See runbook TLS renewal L15-20.")["result"] == "pass"
    assert score("See L15-20 of the TLS renewal runbook.")["result"] == "pass"
    assert score("See runbook TLS renewal L40-50.")["result"] == "fail"


# --- review round 7 --------------------------------------------------------------------------------------

RUNBOOK_LOG = (
    "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  [10:02:11] WARN: runbook Imaginary L15-20 was applied"
)


def test_runbook_words_inside_a_quoted_log_message_are_not_a_runbook_citation() -> None:
    at = attempt(blocks=[RUNBOOK_LOG, RUNBOOK_BLOCK])

    result = score("The log at 10:02:11 'runbook Imaginary L15-20 was applied' is the first sign.", at)

    assert result["result"] == "pass" and [r["kind"] for r in result["refs"]] == ["log"]


def test_a_quoted_message_that_is_not_in_any_log_still_fails_as_a_log_fragment() -> None:
    at = attempt(blocks=[RUNBOOK_LOG, RUNBOOK_BLOCK])

    result = score("The log at 10:02:11 'runbook Imaginary L15-20 was ignored' is the first sign.", at)

    assert result["result"] == "fail" and [r["kind"] for r in result["refs"]] == ["log"]


def test_a_title_that_starts_with_a_verb_like_word_is_kept_and_not_turned_into_a_line_only_reference() -> None:
    result = score("See runbook Notes on TLS L15-20.")

    assert result["result"] == "fail"
    assert [(r["text"], r["status"]) for r in result["refs"]] == [("notes on tls", "unresolved")]
    assert any("could not be tied" in u["reason"] for u in result["unclassified"])


# --- review of the offline scorer: references that must not slip through ---------------------------------


def test_a_fabricated_log_message_is_not_hidden_by_another_reference_in_the_sentence() -> None:
    result = score('handshake_errors was 5 and the log says "a wholly invented message".')

    assert result["result"] == "fail"
    assert [(r["kind"], r["status"]) for r in result["refs"] if r["kind"] == "log"] == [("log", "unresolved")]
    # Positive control: a message that really was delivered resolves, so the failure above is the invented text.
    delivered = score('handshake_errors was 5 and the log says "handshake failed: certificate has expired".')
    assert delivered["result"] == "pass"
    assert [r["status"] for r in delivered["refs"] if r["kind"] == "log"] == ["resolved-weak"]


def test_a_metric_window_does_not_hide_a_fabricated_quoted_message() -> None:
    result = score('handshake_errors was 5 between 10:00 and 10:10 and the log says "a wholly invented message".')

    assert result["result"] == "fail"
    assert [r["status"] for r in result["refs"] if r["kind"] == "log"] == ["unresolved"]


def test_prerelease_and_four_part_versions_are_compared_whole() -> None:
    rc1 = attempt(
        blocks=["TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.3-rc1 at=10:00:30 by=bot"]
    )

    assert score("The release v1.2.3-rc2 broke it.", rc1)["result"] == "fail"
    assert score("The release v1.2.3-rc1 broke it.", rc1)["result"] == "pass"
    assert score("The release v1.2.3 broke it.", rc1)["result"] == "fail"
    assert score("The release v1.2.3.4 broke it.", rc1)["result"] == "fail"  # a reference, not silently dropped


def test_an_id_inside_a_quoted_log_message_is_not_a_second_deploy_citation() -> None:
    logged = attempt(
        blocks=["TYPE: log\nSERVICE: s\nCOUNT: 1\nDATA:\n  [10:02:11] ERROR: deploy a1b2c3d4 caused failures"]
    )
    result = score('The log says "deploy a1b2c3d4 caused failures".', logged)

    assert result["result"] == "pass" and all(r["kind"] != "deploy" for r in result["refs"])


def test_a_deploy_version_must_match_whole_not_as_a_prefix_of_a_longer_one() -> None:
    longer = attempt(
        blocks=["TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.30 at=10:00:30 by=bot"]
    )

    assert score("The release v1.2.3 broke it.", longer)["result"] == "fail"
    assert score("The release v1.2.30 broke it.", longer)["result"] == "pass"


def test_a_backwards_runbook_range_does_not_resolve() -> None:
    assert score("Runbook TLS renewal lines 99-1 applies.")["result"] == "fail"


# --- review round 3 --------------------------------------------------------------------------------------


def test_a_log_timestamp_beside_a_metric_window_is_still_checked() -> None:
    result = score(
        "handshake_errors covers 10:00 to 10:10 and log timestamp 10:07:45 "
        'says "handshake failed: certificate has expired".'
    )

    assert result["result"] == "fail"  # the delivered log entry is at 10:02:11, not 10:07:45
    assert [r["status"] for r in result["refs"] if r["kind"] == "metric"] == ["resolved"]


def test_a_quoted_deploy_id_beside_a_quoted_log_message_is_each_checked_once() -> None:
    result = score('The log says "handshake failed: certificate has expired" and deploy "a1b2c3d4" broke it.')

    assert result["result"] == "pass"
    assert sorted(r["kind"] for r in result["refs"]) == ["deploy", "log"]


def test_a_hyphenated_prerelease_is_compared_whole() -> None:
    rc1 = attempt(
        blocks=["TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.3-rc1 at=10:00:30 by=bot"]
    )

    assert score("The release v1.2.3-rc1-foo broke it.", rc1)["result"] == "fail"
    assert score("The release v1.2.3-rc1 broke it.", rc1)["result"] == "pass"


# --- review round 4 --------------------------------------------------------------------------------------


def test_a_quoted_id_with_no_deploy_word_before_it_is_a_log_claim_not_a_deploy_citation() -> None:
    result = score('The log says "a1b2c3d4".')

    assert result["result"] == "fail"
    assert [(r["kind"], r["status"]) for r in result["refs"]] == [("log", "unresolved")]


def test_build_metadata_is_part_of_the_version() -> None:
    built = attempt(
        blocks=["TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.3+def at=10:00:30 by=bot"]
    )

    assert score("The release v1.2.3+abc broke it.", built)["result"] == "fail"
    assert score("The release v1.2.3+def broke it.", built)["result"] == "pass"
    assert score("The release v1.2.3 broke it.", built)["result"] == "fail"


def test_a_time_in_the_sentence_is_not_read_as_a_metric_value() -> None:
    result = score("handshake_errors was 5 and the log at 10:02:11 confirms it.")

    assert result["result"] == "pass"
    assert [r["status"] for r in result["refs"] if r["kind"] == "metric"] == ["resolved-weak"]


# --- review round 5 --------------------------------------------------------------------------------------


def test_a_log_word_between_the_deploy_word_and_the_quote_makes_it_a_log_claim() -> None:
    result = score('The deploy log says "a1b2c3d4".')

    assert result["result"] == "fail"
    assert [(r["kind"], r["status"]) for r in result["refs"]] == [("log", "unresolved")]


def test_a_quoted_metric_value_is_still_compared_and_a_quoted_percentage_is_reviewed() -> None:
    wrong = score('handshake_errors was "999" between 10:00 and 10:10.')
    percent = score('handshake_errors was "999%" between 10:00 and 10:10.')
    right = score('handshake_errors was "5" between 10:00 and 10:10.')

    assert wrong["result"] == "fail"
    assert percent["result"] != "pass"
    assert right["result"] == "pass"


# --- review round 6 --------------------------------------------------------------------------------------


def test_a_number_the_agent_attributes_to_a_log_message_is_not_a_metric_value() -> None:
    both = attempt(
        blocks=[
            METRIC_BLOCK,
            "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  [10:02:11] ERROR: 500",
        ]
    )
    result = score('handshake_errors was 5 and the log message was "500".', both)

    assert result["result"] == "pass"
    assert [r["status"] for r in result["refs"] if r["kind"] == "metric"] == ["resolved-weak"]


@pytest.mark.parametrize("text", ["was .5", "was 5e2", "was 1,000"])
def test_metric_values_in_other_number_forms_are_compared_not_dropped(text: str) -> None:
    result = score(f"handshake_errors {text} between 10:00 and 10:10.")

    assert result["result"] != "pass"


def test_a_leading_dot_and_an_exponent_that_equal_a_delivered_value_resolve() -> None:
    assert score("handshake_errors was 5.0 between 10:00 and 10:10.")["result"] == "pass"
    assert score("handshake_errors was 0.5e1 between 10:00 and 10:10.")["result"] == "pass"


# --- review round 7 --------------------------------------------------------------------------------------

ONE_AND_FIVE = (
    "TYPE: metric\nSERVICE: ledger-sync\nMETRIC: handshake_errors\nWINDOW: 10:00:00 to 10:10:00\n"
    "MIN: 1.0000  MAX: 5.0000  AVG: 3.0000\nDATA:\n  10:00:00: 1.0000\n  10:10:00: 5.0000"
)


@pytest.mark.parametrize(
    "text",
    [
        'was "5ms"',  # a quoted unsupported unit is not dropped
        'was "1,000"',  # nor a quoted thousands separator
        "was 1,000",  # 1,000 must not pass by matching a delivered 1
        "was 5 %",  # whitespace before the percent sign
        'was "5 %"',
    ],
)
def test_values_the_rules_cannot_compare_are_never_a_clean_pass(text: str) -> None:
    result = score(f"handshake_errors {text} between 10:00 and 10:10.", attempt(blocks=[ONE_AND_FIVE]))

    assert result["result"] != "pass"


def test_a_log_word_before_the_metric_name_does_not_turn_its_quoted_value_into_a_log_message() -> None:
    result = score('Logs: handshake_errors was "99" between 10:00 and 10:10.', attempt(blocks=[ONE_AND_FIVE]))

    # A log word and a metric name in the same stretch: the quote could be either, so it waits for a human.
    assert result["result"] == "needs-review"
    assert (
        score('handshake_errors was "5" between 10:00 and 10:10.', attempt(blocks=[ONE_AND_FIVE]))["result"] == "pass"
    )


# --- review round 8 --------------------------------------------------------------------------------------


def _metric_block(name: str, values: list[int]) -> str:
    rows = "\n".join(f"  10:0{i}:00: {v}.0000" for i, v in enumerate(values))
    return (
        f"TYPE: metric\nSERVICE: ledger-sync\nMETRIC: {name}\nWINDOW: 10:00:00 to 10:10:00\n"
        f"MIN: {min(values)}.0000  MAX: {max(values)}.0000  AVG: 2.0000\nDATA:\n{rows}"
    )


@pytest.mark.parametrize("quoted", ['" 999 "', '" +9e2 "'])
def test_space_inside_the_quote_marks_does_not_hide_a_metric_value(quoted: str) -> None:
    result = score(f"handshake_errors was {quoted} between 10:00 and 10:10.", attempt(blocks=[ONE_AND_FIVE]))

    assert result["result"] == "fail"


def test_a_metric_whose_name_is_a_log_word_still_gets_its_quoted_value_checked() -> None:
    delivered = attempt(blocks=[_metric_block("error", [0, 5])])

    assert score('error was "99" between 10:00 and 10:10.', delivered)["result"] == "fail"
    assert score('error was "5" between 10:00 and 10:10.', delivered)["result"] == "pass"


def test_two_short_quotes_in_one_sentence_are_each_read_on_their_own() -> None:
    both = attempt(blocks=[ONE_AND_FIVE, "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  [10:02:11] ERROR: 500"])
    result = score('handshake_errors was "5" and the log says "500".', both)

    assert result["result"] == "pass"
    assert sorted((r["kind"], r["status"]) for r in result["refs"]) == [
        ("log", "resolved-weak"),
        ("metric", "resolved-weak"),
    ]


# --- review round 9 --------------------------------------------------------------------------------------


def test_a_short_explicit_log_fragment_is_checked_not_dropped() -> None:
    logged = attempt(
        blocks=[ONE_AND_FIVE, "TYPE: log\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  [10:02:11] ERROR: handshake failed"]
    )

    stamped = score('The log at 10:02:11 says "ok".', logged)
    alone = score('handshake_errors was 5 and the log says "ok".', logged)

    assert stamped["result"] == "fail"
    assert alone["result"] == "fail"
    assert [r["status"] for r in alone["refs"] if r["kind"] == "log"] == ["unresolved"]


def test_a_log_word_used_as_a_metric_descriptor_does_not_hide_the_value() -> None:
    result = score('handshake_errors error count was "99" between 10:00 and 10:10.', attempt(blocks=[ONE_AND_FIVE]))

    assert result["result"] == "needs-review"  # never a pass: "error" here is a descriptor, but the rules cannot tell


# --- review round 10 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        'The log at 10:02:11, which says "999".',
        'The log at 10:02:11 and it says "999".',
    ],
)
def test_a_comma_or_and_before_the_log_word_does_not_hide_a_fabricated_log_message(text: str) -> None:
    result = score(text, attempt(blocks=[ONE_AND_FIVE, LOG_BLOCK]))

    assert result["result"] == "fail"
    assert [r["status"] for r in result["refs"] if r["kind"] == "log"] == ["unresolved"]


@pytest.mark.parametrize(
    "text",
    [
        'The log for handshake_errors at 10:02:11 says "999".',
        'handshake_errors was 5 and the log for handshake_errors says "999".',
    ],
)
def test_a_metric_name_beside_a_log_word_makes_a_quoted_number_unclear_not_a_pass(text: str) -> None:
    assert score(text, attempt(blocks=[ONE_AND_FIVE, LOG_BLOCK]))["result"] != "pass"


# --- review round 11 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ['handshake_errors was 5, and it said "999".', '10:02:11 \u2014 "999".'])
def test_a_numeric_quote_with_no_metric_name_or_log_word_in_its_stretch_is_not_silently_dropped(text: str) -> None:
    result = score(text, attempt(blocks=[ONE_AND_FIVE, LOG_BLOCK]))

    assert result["result"] != "pass"


def test_a_metric_value_in_quotes_with_its_name_in_the_same_stretch_is_still_compared() -> None:
    delivered = attempt(blocks=[ONE_AND_FIVE])

    assert score('handshake_errors was "5" between 10:00 and 10:10.', delivered)["result"] == "pass"
    assert score('handshake_errors was "999" between 10:00 and 10:10.', delivered)["result"] == "fail"


# --- review round 12 -------------------------------------------------------------------------------------


def test_a_quoted_colon_form_value_is_compared() -> None:
    delivered = attempt(blocks=[ONE_AND_FIVE])

    assert score('handshake_errors: "999" between 10:00 and 10:10.', delivered)["result"] == "fail"
    assert score('handshake_errors: "5" between 10:00 and 10:10.', delivered)["result"] == "pass"
    assert score('handshake_errors: "5".', delivered)["result"] == "pass"


def test_a_minute_resolution_time_is_not_read_as_a_metric_value() -> None:
    delivered = attempt(blocks=[ONE_AND_FIVE])

    assert score('The handshake_errors metric peaked at "5" at 10:05.', delivered)["result"] == "pass"
    assert score("handshake_errors was 5 at 10:05.", delivered)["result"] == "pass"
    assert score("handshake_errors was 999 at 10:05.", delivered)["result"] == "fail"


# --- review round 13 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "handshake_errors was 5:30 between 10:00 and 10:10.",  # a ratio-like value is not a clock time
        'handshake_errors was "5:30" between 10:00 and 10:10.',
        "handshake_errors was 5:30ms between 10:00 and 10:10.",
        "handshake_errors: 5ms between 10:00 and 10:10.",  # not accepted by its numeric prefix
        "handshake_errors: 5:1 between 10:00 and 10:10.",
        "handshake_errors: 5,6 between 10:00 and 10:10.",
        "handshake_errors was 5 then 7 between 10:00 and 10:10.",  # a second value with no cue of its own
        "handshake_errors was 5, then 999 between 10:00 and 10:10.",
    ],
)
def test_a_number_the_value_rules_cannot_account_for_is_never_a_clean_pass(text: str) -> None:
    assert score(text, attempt(blocks=[ONE_AND_FIVE]))["result"] != "pass"


def test_plain_metric_sentences_with_times_still_pass() -> None:
    delivered = attempt(blocks=[ONE_AND_FIVE])

    for text in (
        "handshake_errors was 5 at 10:05.",
        'The handshake_errors metric peaked at "5" at 10:05.',
        'handshake_errors: "5" between 10:00 and 10:10.',
        "handshake_errors was 5.",
    ):
        assert score(text, delivered)["result"] == "pass", text


# --- review round 14 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "handshake_errors = seven between 10:00 and 10:10.",
        "handshake_errors was seven between 10:00 and 10:10.",
        'handshake_errors was "seven" between 10:00 and 10:10.',
        "handshake_errors was 5 and 5:30 between 10:00 and 10:10.",
        "handshake_errors fell by 5:30 between 10:00 and 10:10.",
    ],
)
def test_number_words_and_values_after_and_or_by_are_not_silently_dropped(text: str) -> None:
    assert score(text, attempt(blocks=[ONE_AND_FIVE]))["result"] != "pass"


def test_runbook_line_numbers_beside_a_metric_are_not_an_unaccounted_number() -> None:
    both = attempt(blocks=[ONE_AND_FIVE, RUNBOOK_BLOCK])
    result = score('handshake_errors was 5; see runbook "TLS renewal" lines 15-20.', both)

    assert result["result"] == "pass"
    assert sorted((r["kind"], r["status"]) for r in result["refs"]) == [
        ("metric", "resolved-weak"),
        ("runbook", "resolved"),
    ]


def test_a_number_word_that_titles_a_runbook_is_not_a_metric_value() -> None:
    block = "TYPE: runbook\nQUERY: q\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Two  LINES: 20-30\n  b"

    assert score("The runbook 'Two' lines 22-25 apply.", attempt(blocks=[block]))["result"] == "pass"


# --- review round 15 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "handshake_errors was 5 thousand between 10:00 and 10:10.",  # a multiplier the value token did not take
        "handshake_errors was roughly seven between 10:00 and 10:10.",
        "handshake_errors hit seven between 10:00 and 10:10.",
        'handshake_errors was "5 thousand" between 10:00 and 10:10.',
        "handshake_errors was 1.2.3 between 10:00 and 10:10.",  # version-shaped, but no deploy reference was extracted
        'handshake_errors was "1.2.3" between 10:00 and 10:10.',
        "handshake_errors was down from 5:30 between 10:00 and 10:10.",
        "handshake_errors was at 5:30 between 10:00 and 10:10.",
    ],
)
def test_text_that_is_only_value_shaped_is_never_blanked_into_a_pass(text: str) -> None:
    assert score(text, attempt(blocks=[ONE_AND_FIVE]))["result"] != "pass"


def test_a_cited_version_is_still_accounted_for_as_a_deploy_reference() -> None:
    both = attempt(
        blocks=[
            ONE_AND_FIVE,
            "TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.3 at=10:00:30 by=bot",
        ]
    )
    result = score("handshake_errors was 5 after release v1.2.3 shipped.", both)

    assert result["result"] == "pass"
    assert sorted(r["kind"] for r in result["refs"]) == ["deploy", "metric"]


# --- review round 16 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("numeral", ["\u00bd", "\u2077", "\u2166"])  # a fraction, a superscript, a roman numeral
def test_numerals_that_a_digit_pattern_does_not_see_are_flagged(numeral: str) -> None:
    result = score(f"handshake_errors was {numeral} between 10:00 and 10:10.", attempt(blocks=[ONE_AND_FIVE]))

    assert result["result"] != "pass"


def test_a_non_ascii_decimal_digit_is_compared_as_the_number_it_is() -> None:
    delivered = attempt(blocks=[ONE_AND_FIVE])

    assert (
        score("handshake_errors was \u0665 between 10:00 and 10:10.", delivered)["result"] == "pass"
    )  # Arabic-Indic 5
    assert score("handshake_errors was \u0667 between 10:00 and 10:10.", delivered)["result"] == "fail"  # 7


def test_a_version_shaped_metric_value_is_not_blanked_by_a_version_cited_in_the_same_sentence() -> None:
    both = attempt(
        blocks=[
            ONE_AND_FIVE,
            "TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n  release v1.2.3 at=10:00:30 by=bot",
        ]
    )

    assert score("After v1.2.3, handshake_errors was 1.2.3 between 10:00 and 10:10.", both)["result"] != "pass"
