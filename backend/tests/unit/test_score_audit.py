"""The citation audit ledger (docs/decision-log.md D-3, docs/TASKS.md item 12).

Synthetic keys, texts, evidence and ledgers only. The point of every test here is the same: an audit counts only
when it is complete and current, and nothing takes the place of one that is not.
"""

import ast
import copy
import json
from pathlib import Path
from typing import Any

import pytest
from evaluator import score_audit as audit

from tests.scoring_support import (
    AUDIT_DELIVERED,
    AUDIT_REVIEW_TEXT,
    aid,
    audit_inputs,
    key_for,
    make_correction,
    make_extraction,
    make_signoff,
    occurrence,
    original_occurrences,
    span_of,
)

INPUTS = audit_inputs()
OTHER = audit_inputs(aid(2))
CANARY = "zq9canary-reviewer-words"


def ledger(*corrections: dict[str, Any], inputs: audit.AuditInputs = INPUTS, sign: bool = True) -> list[dict[str, Any]]:
    """An extraction, the given corrections in order, and (by default) a sign-off made after the last of them."""
    records = [make_extraction(inputs), *corrections]
    if sign:
        records.append(make_signoff(inputs, records, seq=records[-1]["seq"] + 1))
    return records


def delete_first(seq: int = 2) -> dict[str, Any]:
    return make_correction(INPUTS, "delete", ruling="false_positive", targets=["e0"], replacements=[], seq=seq)


def status(records: list[Any], inputs: audit.AuditInputs = INPUTS) -> audit.AuditState:
    return audit.check_audit(records, inputs)


# --- a complete audit ---------------------------------------------------------------------------------------------


def test_an_unchanged_inventory_with_an_explicit_signoff_is_complete() -> None:
    state = status(ledger())

    assert state.status == "complete" and state.problems == []
    assert state.corrected_inventory is not None and len(state.corrected_inventory) == 3
    assert state.distinct is not None and [d["kind"] for d in state.distinct] == ["log", "metric", "deploy"]


def test_an_unchanged_inventory_without_a_signoff_is_only_pending() -> None:
    state = status(ledger(sign=False))

    assert state.status == "pending" and state.problems == ["no_signoff"]
    # The audit tool can see the working inventory. Nothing downstream is given a result.
    assert state.working_inventory is not None and len(state.working_inventory) == 3
    assert state.corrected_inventory is None and state.distinct is None


def test_an_empty_inventory_needs_an_explicit_signoff_too() -> None:
    bare = [make_extraction(INPUTS, [])]

    assert status(bare).status == "pending"
    signed = [*bare, make_signoff(INPUTS, bare, seq=2)]
    state = status(signed)
    assert state.status == "complete" and state.corrected_inventory == [] and state.distinct == []


def test_no_records_at_all_is_pending_and_never_complete() -> None:
    state = status([])

    assert state.status == "pending" and state.problems == ["no_records"] and state.working_inventory is None


def test_corrections_without_a_signoff_do_not_mean_an_audit_happened() -> None:
    state = status(ledger(delete_first(), sign=False))

    assert state.status == "pending" and state.corrected_inventory is None


# --- the original extraction is preserved -------------------------------------------------------------------------


def test_corrections_never_touch_the_original_extraction() -> None:
    records = ledger(delete_first())
    before = copy.deepcopy(records[0])

    state = status(records)

    assert records[0] == before
    assert state.corrected_inventory is not None and len(state.corrected_inventory) == 2


def test_a_second_extraction_cannot_replace_the_first() -> None:
    records = [make_extraction(INPUTS, seq=1), make_extraction(INPUTS, [], seq=2)]

    assert status(records).problems == ["duplicate_extraction"]


# --- every kind of correction -------------------------------------------------------------------------------------


def corrected(*corrections: dict[str, Any]) -> list[dict[str, Any]]:
    state = status(ledger(*corrections))
    assert state.status == "complete", (state.status, state.problems)
    assert state.corrected_inventory is not None
    return state.corrected_inventory


def rows(inventory: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """What an inventory says, without the names occurrences were given, in text order."""
    return [
        (o["start"], o["end"], o["kind"], o["fields"], o["block_ids"], o["resolution"])
        for o in sorted(inventory, key=lambda o: (o["start"], o["end"], o["reference_id"]))
    ]


LOG_ROW = (*span_of("10:02:11"), "log", {"timestamp": "10:02:11", "message": None}, ["b1"], "resolved_weak")
METRIC_ROW = (
    *span_of("handshake_errors"),
    "metric",
    {"metric": "handshake_errors", "window": None, "value": None},
    ["b2"],
    "resolved_weak",
)
DEPLOY_ROW = (*span_of("a1b2c3d4"), "deploy", {"sha": "a1b2c3d4", "version": None}, ["b3"], "resolved")


def test_an_addition_adds_an_omitted_reference_and_leaves_the_rest_alone() -> None:
    new = occurrence("rotated the bundle", "runbook", {"title": "TLS renewal"}, ["b4"], "resolved_weak")
    correction = make_correction(INPUTS, "add", ruling="omitted_reference", targets=[], replacements=[new], seq=2)
    result = corrected(correction)

    runbook = (
        *span_of("rotated the bundle"),
        "runbook",
        {"title": "tls renewal", "lines": None},
        ["b4"],
        "resolved_weak",
    )
    assert rows(result) == [LOG_ROW, METRIC_ROW, DEPLOY_ROW, runbook]
    assert {o["occ_id"] for o in result} == {"e0", "e1", "e2", f"{correction['record_id']}.0"}


def test_a_deletion_removes_a_false_positive_and_leaves_the_others_exactly_as_they_were() -> None:
    result = sorted(corrected(delete_first()), key=lambda o: o["occ_id"])

    metric, deploy = span_of("handshake_errors"), span_of("a1b2c3d4")
    assert [
        (o["occ_id"], o["start"], o["end"], o["kind"], o["fields"], o["block_ids"], o["resolution"]) for o in result
    ] == [
        (
            "e1",
            *metric,
            "metric",
            {"metric": "handshake_errors", "window": None, "value": None},
            ["b2"],
            "resolved_weak",
        ),
        ("e2", *deploy, "deploy", {"sha": "a1b2c3d4", "version": None}, ["b3"], "resolved"),
    ]


def test_a_field_change_replaces_the_reference_and_its_resolution() -> None:
    changed = occurrence(
        "10:02:11", "log", {"timestamp": "10:02:11", "message": "upstream handshake failed"}, ["b1"], "resolved"
    )
    correction = make_correction(INPUTS, "change", ruling="wrong_fields", targets=["e0"], replacements=[changed], seq=2)
    result = corrected(correction)

    log = (
        *span_of("10:02:11"),
        "log",
        {"timestamp": "10:02:11", "message": "upstream handshake failed"},
        ["b1"],
        "resolved",
    )
    assert rows(result) == [log, METRIC_ROW, DEPLOY_ROW]
    assert {o["occ_id"] for o in result} == {f"{correction['record_id']}.0", "e1", "e2"}


def test_a_kind_change_is_a_change() -> None:
    other_kind = occurrence("10:02:11", "metric", {"metric": "handshake_errors"}, ["b2"], "resolved_weak")
    result = corrected(
        make_correction(INPUTS, "change", ruling="wrong_kind", targets=["e0"], replacements=[other_kind], seq=2)
    )

    relabelled = (*span_of("10:02:11"), "metric", METRIC_ROW[3], ["b2"], "resolved_weak")
    assert rows(result) == [relabelled, METRIC_ROW, DEPLOY_ROW]
    assert {o["occ_id"] for o in result} == {f"{0xA0002:032x}.0", "e1", "e2"}


def test_a_split_turns_one_occurrence_into_several_inside_its_span() -> None:
    span = span_of("failed at 10:02:11 with a handshake error")
    both = occurrence(span, "log", {"timestamp": "10:02:11", "message": "handshake error"}, ["b1"], "resolved")
    first = make_correction(
        INPUTS,
        "change",
        ruling="wrong_fields",
        targets=["e0"],
        replacements=[both],
        seq=2,
    )
    state_before = corrected(first)
    wide = next(o for o in state_before if o["kind"] == "log")

    part_a = occurrence(
        (wide["start"], wide["start"] + 10), "log", {"timestamp": "10:02:11", "message": None}, ["b1"], "resolved_weak"
    )
    part_b = occurrence(
        (wide["start"] + 12, wide["end"]),
        "log",
        {"timestamp": None, "message": "handshake error"},
        ["b1"],
        "resolved_weak",
    )
    result = corrected(
        first,
        make_correction(
            INPUTS,
            "split",
            ruling="wrongly_merged",
            targets=[wide["occ_id"]],
            replacements=[part_a, part_b],
            seq=3,
        ),
    )

    metric, deploy = span_of("handshake_errors"), span_of("a1b2c3d4")
    assert rows(result) == [
        (wide["start"], wide["start"] + 10, "log", {"timestamp": "10:02:11", "message": None}, ["b1"], "resolved_weak"),
        (
            wide["start"] + 12,
            wide["end"],
            "log",
            {"timestamp": None, "message": "handshake error"},
            ["b1"],
            "resolved_weak",
        ),
        (*metric, "metric", {"metric": "handshake_errors", "window": None, "value": None}, ["b2"], "resolved_weak"),
        (*deploy, "deploy", {"sha": "a1b2c3d4", "version": None}, ["b3"], "resolved"),
    ]
    split_id = f"{0xA0003:032x}"
    ids = [o["occ_id"] for o in result]
    assert wide["occ_id"] not in ids  # the target is gone
    assert len(set(ids)) == len(ids)
    assert set(ids) == {f"{split_id}.0", f"{split_id}.1", "e1", "e2"}


def test_a_merge_turns_several_occurrences_into_one_that_covers_them() -> None:
    cover_span = (span_of("10:02:11")[0], span_of("handshake_errors")[1])
    cover = occurrence(cover_span, "log", {"message": "handshake"}, ["b1"])
    result = corrected(
        make_correction(INPUTS, "merge", ruling="wrongly_split", targets=["e0", "e1"], replacements=[cover], seq=2)
    )

    assert rows(result) == [
        (*cover_span, "log", {"timestamp": None, "message": "handshake"}, ["b1"], "resolved"),
        (*span_of("a1b2c3d4"), "deploy", {"sha": "a1b2c3d4", "version": None}, ["b3"], "resolved"),
    ]
    assert {o["occ_id"] for o in result} == {f"{0xA0002:032x}.0", "e2"}


def test_the_corrected_inventory_hash_does_not_depend_on_the_route_taken() -> None:
    # The same inventory two ways: an extraction that already has the log entry, and one that lacks it plus an
    # addition that puts it back.
    lacking = [
        make_extraction(INPUTS, original_occurrences()[1:]),
        make_correction(
            INPUTS,
            "add",
            ruling="omitted_reference",
            targets=[],
            replacements=[_strip_id(original_occurrences()[0])],
            seq=2,
        ),
    ]

    full = status([make_extraction(INPUTS)])
    route = status(lacking)

    assert full.corrected_inventory_sha256 is not None
    assert full.corrected_inventory_sha256 == route.corrected_inventory_sha256


def _strip_id(occ: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in occ.items() if k != "occ_id"}


# --- distinct references ------------------------------------------------------------------------------------------


def test_the_same_reference_at_two_places_is_one_distinct_reference_with_both_occurrences() -> None:
    twice = AUDIT_REVIEW_TEXT + " Again, deploy A1B2C3D4 is the one."
    inputs = audit_inputs(review_text=twice)
    second = occurrence(span_of("A1B2C3D4", twice), "deploy", {"sha": "  A1B2C3D4 "}, ["b3"], occ_id="e3")
    # The spans above index `twice`, so build the extraction against inputs that use it.
    first = occurrence(span_of("a1b2c3d4", twice), "deploy", {"sha": "a1b2c3d4"}, ["b3"], occ_id="e0")
    records = [make_extraction(inputs, [first, second])]
    records.append(make_signoff(inputs, records, seq=2))

    state = status(records, inputs)

    assert state.status == "complete" and state.corrected_inventory is not None and state.distinct is not None
    assert len(state.corrected_inventory) == 2 and len(state.distinct) == 1
    assert state.distinct[0]["occurrences"] == [
        {"start": first["start"], "end": first["end"]},
        {"start": second["start"], "end": second["end"]},
    ]
    assert first["start"] != second["start"]


def test_canonical_fields_ignore_case_and_whitespace_in_text_and_keep_kinds_apart() -> None:
    a = audit.canonical_fields("log", {"timestamp": "10:02:11", "message": "Upstream   Handshake FAILED"})
    b = audit.canonical_fields("log", {"timestamp": "10:02:11", "message": "upstream handshake failed"})

    assert a == b
    assert audit.reference_id("log", a) != audit.reference_id("deploy", {"sha": "a1b2c3d4", "version": None})
    assert audit.canonical_fields("deploy", {"sha": "a1b2c3d4"}) == {"sha": "a1b2c3d4", "version": None}


# --- binding: every field of a sign-off ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", audit.SIGNOFF_BINDING_FIELDS)
def test_a_signoff_whose_binding_differs_in_any_field_is_stale(name: str) -> None:
    records = ledger()
    wrong: Any = "x" if name not in ("ledger_revision",) else 99
    records[-1]["binding"][name] = wrong
    if name == "protocol_version":
        # The record's own protocol version has to agree with its binding, so change both: a record that was
        # made under another protocol, rather than one that contradicts itself.
        records[-1]["protocol_version"] = wrong

    state = status(records)

    assert state.status == "rejected_stale" and name in state.stale_fields
    assert state.corrected_inventory is None and state.distinct is None


@pytest.mark.parametrize("name", audit.SIGNOFF_BINDING_FIELDS)
def test_a_signoff_missing_a_binding_field_is_incomplete(name: str) -> None:
    records = ledger()
    del records[-1]["binding"][name]

    state = status(records)

    assert state.status == "rejected_incomplete" and "signoff:binding_incomplete" in state.problems


def test_a_signoff_with_an_extra_binding_field_is_incomplete() -> None:
    records = ledger()
    records[-1]["binding"]["note"] = "fine"

    assert status(records).status == "rejected_incomplete"


# --- binding: the inputs themselves -------------------------------------------------------------------------------


def stale_after(changed: audit.AuditInputs) -> audit.AuditState:
    """The audit of a ledger made for INPUTS, judged against inputs that have since changed."""
    return status(ledger(), changed)


def test_changed_final_text_is_stale() -> None:
    state = stale_after(audit_inputs(final_text=audit_inputs().final_text + " Extra."))

    assert state.status == "rejected_stale" and "final_text_sha256" in state.stale_fields


def test_changed_anonymized_review_text_is_stale() -> None:
    state = stale_after(audit_inputs(review_text=AUDIT_REVIEW_TEXT + " Extra."))

    assert state.status == "rejected_stale" and "review_text_sha256" in state.stale_fields


def test_changed_delivered_context_is_stale() -> None:
    state = stale_after(audit_inputs(delivered=AUDIT_DELIVERED[:3]))

    assert state.status == "rejected_stale" and "delivered_context_sha256" in state.stale_fields


def test_a_context_that_was_not_captured_is_a_different_context_from_an_empty_one() -> None:
    assert audit.delivered_context_sha256(None) != audit.delivered_context_sha256([])
    assert audit.delivered_context_sha256(AUDIT_DELIVERED) == audit.delivered_context_sha256(AUDIT_DELIVERED[::-1])


def test_a_key_edited_under_the_same_key_version_is_stale() -> None:
    edited = key_for("checkout-500s")
    edited["area_terms"] = [*edited["area_terms"], "a-new-term"]

    state = stale_after(audit_inputs(key=edited))

    assert edited["key_version"] == key_for("checkout-500s")["key_version"]
    assert state.status == "rejected_stale" and state.stale_fields == ["key_content_sha256"]


@pytest.mark.parametrize(
    ("changed", "field"),
    [
        (audit_inputs(keys_version="k2"), "keys_version"),
        (audit_inputs(anonymization_version="a-next"), "anonymization_version"),
        (audit_inputs(scenario_id="payments-timeouts"), "scenario_id"),
        (audit_inputs(aid(2)), "attempt_id"),
    ],
)
def test_other_changed_inputs_are_stale(changed: audit.AuditInputs, field: str) -> None:
    state = stale_after(changed)

    assert state.status == "rejected_stale" and field in state.stale_fields


def test_a_ledger_made_under_another_protocol_version_is_stale_not_current() -> None:
    records = ledger()
    for rec in records:
        rec["protocol_version"] = "0"
        rec["binding"]["protocol_version"] = "0"

    state = status(records)

    assert state.status == "rejected_stale" and "protocol_version" in state.stale_fields


def test_a_ledger_whose_record_disagrees_with_its_own_binding_on_protocol_is_incomplete() -> None:
    records = ledger()
    records[0]["protocol_version"] = "0"

    assert "extraction:protocol_version_disagrees_with_binding" in status(records).problems


def test_an_extraction_made_against_other_text_is_stale_and_blocks_the_attempt() -> None:
    records = ledger()
    records[0]["binding"]["review_text_sha256"] = "0" * 64

    state = status(records)

    assert state.status == "rejected_stale" and state.corrected_inventory is None


# --- corrections after a sign-off ---------------------------------------------------------------------------------


def test_a_correction_after_a_signoff_invalidates_it_until_it_is_signed_again() -> None:
    records = ledger()
    assert status(records).status == "complete"

    records.append(delete_first(seq=records[-1]["seq"] + 1))
    after = status(records)
    assert after.status == "rejected_stale" and "ledger_revision" in after.stale_fields
    assert after.corrected_inventory is None

    records.append(make_signoff(INPUTS, records, seq=records[-1]["seq"] + 1))
    resigned = status(records)
    assert resigned.status == "complete" and resigned.corrected_inventory is not None
    assert len(resigned.corrected_inventory) == 2


def test_a_correction_that_changes_nothing_in_the_hash_still_invalidates_the_signoff() -> None:
    # Add a reference and delete it again: the inventory ends where it started, but the ledger moved on.
    records = ledger()
    extra = occurrence("rotated the bundle", "runbook", {"title": "TLS renewal"}, ["b4"], "resolved_weak")
    seq = records[-1]["seq"]
    add = make_correction(INPUTS, "add", ruling="omitted_reference", targets=[], replacements=[extra], seq=seq + 1)
    remove = make_correction(
        INPUTS, "delete", ruling="false_positive", targets=[f"{add['record_id']}.0"], replacements=[], seq=seq + 2
    )
    records += [add, remove]

    state = status(records)

    assert state.corrected_inventory_sha256 == status(ledger()).corrected_inventory_sha256
    assert state.status == "rejected_stale" and "ledger_revision" in state.stale_fields


def test_a_signoff_placed_before_a_correction_is_stale_even_if_its_binding_claims_the_new_revision() -> None:
    records = [make_extraction(INPUTS)]
    correction = delete_first(seq=3)
    forged = make_signoff(INPUTS, [*records, correction], seq=2)  # binding built on the later ledger, seq earlier
    forged["seq"] = 2
    forged["record_id"] = f"{0xB0002:032x}"

    state = status([records[0], forged, correction])

    assert state.status == "rejected_stale" and "ledger_revision" in state.stale_fields


# --- no fallback --------------------------------------------------------------------------------------------------


def test_a_later_incomplete_signoff_does_not_fall_back_to_the_earlier_complete_one() -> None:
    records = ledger()
    assert status(records).status == "complete"
    later = make_signoff(INPUTS, records, seq=records[-1]["seq"] + 1)
    del later["reviewer"]

    state = status([*records, later])

    assert state.status == "rejected_incomplete" and state.corrected_inventory is None


def test_a_later_stale_signoff_does_not_fall_back_to_the_earlier_complete_one() -> None:
    records = ledger()
    later = make_signoff(INPUTS, records, seq=records[-1]["seq"] + 1)
    later["binding"]["final_text_sha256"] = "0" * 64

    state = status([*records, later])

    assert state.status == "rejected_stale" and state.corrected_inventory is None and state.distinct is None


def test_a_superseded_malformed_signoff_is_ignored_when_a_later_one_is_good() -> None:
    records = ledger()
    broken = make_signoff(INPUTS, records[:-1], seq=2)
    broken["audit_complete"] = "yes"
    # Written earlier than the good sign-off: seq 2 broken, seq 3 good.
    good = make_signoff(INPUTS, records[:-1], seq=3)

    assert status([records[0], broken, good]).status == "complete"


def test_a_malformed_correction_blocks_the_whole_attempt_with_no_automatic_fallback() -> None:
    bad = delete_first()
    bad["action"] = "erase"
    records = [make_extraction(INPUTS), bad]

    state = status(records)

    assert state.status == "rejected_incomplete" and state.working_inventory is None


def test_a_legacy_per_reference_decision_is_not_an_audit() -> None:
    legacy = {"kind": "citation", "attempt_id": INPUTS.attempt_id, "item": "log-0123456789", "ruling": "resolved"}

    state = status([make_extraction(INPUTS), legacy])

    assert state.status == "rejected_incomplete" and "record_type_invalid" in state.problems


# --- the shape of every record ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [f for f in audit.RECORD_FIELDS["signoff"] if f != "record_type"])
def test_a_signoff_missing_any_field_is_incomplete(name: str) -> None:
    records = ledger()
    del records[-1][name]

    state = status(records)

    assert state.status == "rejected_incomplete" and f"signoff:missing:{name}" in state.problems


@pytest.mark.parametrize("name", [f for f in audit.RECORD_FIELDS["correction"] if f != "record_type"])
def test_a_correction_missing_any_field_is_incomplete(name: str) -> None:
    correction = delete_first()
    del correction[name]

    state = status([make_extraction(INPUTS), correction])

    assert state.status == "rejected_incomplete" and f"correction:missing:{name}" in state.problems


@pytest.mark.parametrize("name", [f for f in audit.RECORD_FIELDS["extraction"] if f != "record_type"])
def test_an_extraction_missing_any_field_is_incomplete(name: str) -> None:
    extraction = make_extraction(INPUTS)
    del extraction[name]

    assert status([extraction]).status == "rejected_incomplete"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"reviewer": "  "}, "reviewer_missing"),
        ({"reviewer": None}, "reviewer_missing"),
        ({"timestamp": "yesterday"}, "timestamp_invalid"),
        ({"timestamp": "2026-12-23T11:00:00"}, "timestamp_invalid"),  # no timezone
        ({"audit_complete": "true"}, "audit_complete_not_true"),
        ({"audit_complete": 1}, "audit_complete_not_true"),
        ({"audit_complete": False}, "audit_complete_not_true"),
        ({"method_version": "0"}, "method_version_invalid"),
        ({"record_id": "abc"}, "record_id_invalid"),
        ({"seq": 0}, "seq_invalid"),
        ({"seq": True}, "seq_invalid"),
        ({"attempt_id": "abc"}, "attempt_id_invalid"),
        ({"binding": "nope"}, "binding_incomplete"),
        ({"extra": 1}, "unknown_field"),
    ],
)
def test_a_malformed_signoff_is_rejected(change: dict[str, Any], problem: str) -> None:
    records = ledger()
    records[-1].update(change)

    state = status(records)

    assert state.status == "rejected_incomplete" and f"signoff:{problem}" in state.problems


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"reason": ""}, "reason_missing"),
        ({"reason": "   "}, "reason_missing"),
        ({"reviewer": ""}, "reviewer_missing"),
        ({"timestamp": "2026-12-23"}, "timestamp_invalid"),
        ({"method_version": 1}, "method_version_invalid"),
        ({"action": ["delete"]}, "action_or_ruling_invalid"),
    ],
)
def test_a_malformed_correction_is_rejected(change: dict[str, Any], problem: str) -> None:
    correction = delete_first()
    correction.update(change)

    state = status([make_extraction(INPUTS), correction])

    assert state.status == "rejected_incomplete" and f"correction:{problem}" in state.problems


def test_a_record_that_is_not_an_object_is_rejected() -> None:
    assert status([make_extraction(INPUTS), "a string"]).status == "rejected_incomplete"
    assert audit.record_problems(None) == ["not_an_object"]
    assert audit.record_problems({"record_type": "note"}) == ["record_type_invalid"]


# --- reference fields ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "fields", "problem"),
    [
        ("diagram", {"x": 1}, "kind_invalid"),
        ("log", "not an object", "fields_not_object"),
        ("log", {}, "fields_empty"),
        ("log", {"timestamp": None, "message": None}, "fields_empty"),
        ("log", {"timestamp": "10:02:11", "extra": 1}, "fields_unknown_key"),
        ("log", {"timestamp": "   "}, "field_value"),
        ("log", {"timestamp": 1002}, "field_type"),
        ("log", {"message": "x" * 501}, "field_value"),
        ("metric", {"window": ["10:00", "10:10"]}, "metric_name_missing"),
        ("metric", {"metric": "m", "window": ["10:00"]}, "window_invalid"),
        ("metric", {"metric": "m", "window": ["10:00", None]}, "window_invalid"),
        ("metric", {"metric": "m", "window": "10:00 to 10:10"}, "window_invalid"),
        ("deploy", {"sha": "xyz"}, "sha_invalid"),
        ("deploy", {"sha": "abc"}, "sha_invalid"),
        ("deploy", {}, "fields_empty"),
        ("runbook", {"lines": [0, 3]}, "lines_invalid"),
        ("runbook", {"lines": [5, 3]}, "lines_invalid"),
        ("runbook", {"lines": [1, 2, 3]}, "lines_invalid"),
        ("runbook", {"lines": [True, 2]}, "field_type"),
        ("runbook", {"lines": [1.5, 2]}, "field_type"),
        ("runbook", {"title": None, "lines": None}, "fields_empty"),
        ("evidence_id", {"evidence_id": "not-a-uuid"}, "evidence_id_invalid"),
        ("evidence_id", {}, "evidence_id_invalid"),
    ],
)
def test_invalid_reference_fields_are_refused(kind: str, fields: Any, problem: str) -> None:
    with pytest.raises(audit._Bad, match=problem):
        audit.canonical_fields(kind, fields)


def test_valid_fields_of_every_kind_are_accepted() -> None:
    assert audit.canonical_fields("metric", {"metric": "Handshake_Errors", "window": ["10:00", "10:10"], "value": "5"})
    assert audit.canonical_fields("runbook", {"title": "TLS renewal", "lines": [12, 30]})["lines"] == [12, 30]
    assert audit.canonical_fields("evidence_id", {"evidence_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12})


def extraction_with(occ: dict[str, Any]) -> list[dict[str, Any]]:
    return [make_extraction(INPUTS, [{**occ, "occ_id": "e0"}])]


@pytest.mark.parametrize(
    ("span", "ok"),
    [
        ((0, 5), True),
        ((0, len(AUDIT_REVIEW_TEXT)), True),
        ((-1, 5), False),
        ((5, 5), False),
        ((6, 5), False),
        ((0, len(AUDIT_REVIEW_TEXT) + 1), False),
        ((True, 5), False),
        ((0.0, 5), False),
        (("0", 5), False),
        ((None, 5), False),
    ],
)
def test_spans_have_to_sit_inside_the_review_text(span: tuple[Any, Any], ok: bool) -> None:
    occ = {
        "start": span[0],
        "end": span[1],
        "kind": "deploy",
        "fields": {"sha": "a1b2c3d4"},
        "block_ids": ["b3"],
        "resolution": "resolved",
    }

    state = status(extraction_with(occ))

    assert (state.status == "pending") is ok
    if not ok:
        assert state.status == "rejected_incomplete"


@pytest.mark.parametrize(
    ("resolution", "block_ids", "problem"),
    [
        ("resolved", [], "resolved_needs_block"),
        ("resolved_weak", [], "resolved_needs_block"),
        ("unresolved", ["b3"], "unresolved_has_block"),
        ("unavailable", [], "unavailable_but_context_captured"),
        ("resolved", ["b9"], "block_not_delivered"),
        ("resolved", ["b1"], "block_kind_mismatch"),
        ("resolved", ["b3", "b3"], "block_ids_invalid"),
        ("resolved", "b3", "block_ids_invalid"),
        ("probably", ["b3"], "resolution_invalid"),
    ],
)
def test_resolutions_have_to_agree_with_the_delivered_evidence(resolution: str, block_ids: Any, problem: str) -> None:
    occ = occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, block_ids, resolution)

    state = status(extraction_with(occ))

    assert state.status == "rejected_incomplete" and state.problems == [f"extraction:{problem}"]


def test_a_reference_the_auditor_could_not_settle_is_kept_as_unresolved_ambiguous() -> None:
    occ = occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, ["b3"], "unresolved_ambiguous")

    assert status(extraction_with(occ)).status == "pending"


def test_an_evidence_id_reference_may_point_at_a_block_of_any_kind() -> None:
    occ = occurrence(
        "a1b2c3d4", "evidence_id", {"evidence_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12}, ["b3"], "resolved"
    )

    assert status(extraction_with(occ)).status == "pending"


# --- delivery context that was never captured ---------------------------------------------------------------------


def test_without_a_captured_context_every_reference_has_to_be_unavailable() -> None:
    inputs = audit_inputs(delivered=None)
    guessed = occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, ["b3"], "resolved")
    unavailable = occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, [], "unavailable", occ_id="e0")

    guess = status([make_extraction(inputs, [{**guessed, "occ_id": "e0"}])], inputs)
    assert guess.status == "rejected_incomplete" and guess.problems == [
        "extraction:context_unavailable_needs_unavailable"
    ]

    records = [make_extraction(inputs, [unavailable])]
    records.append(make_signoff(inputs, records, seq=2))
    state = status(records, inputs)
    assert state.status == "complete" and state.corrected_inventory is not None
    assert [o["resolution"] for o in state.corrected_inventory] == ["unavailable"]


def test_a_ledger_made_with_a_context_is_stale_once_the_context_is_found_missing() -> None:
    state = status(ledger(), audit_inputs(delivered=None))

    assert state.status == "rejected_stale" and "delivered_context_sha256" in state.stale_fields


# --- corrections that cannot be applied ---------------------------------------------------------------------------


def one(action: str, ruling: str, targets: list[str], replacements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        make_extraction(INPUTS),
        make_correction(INPUTS, action, ruling=ruling, targets=targets, replacements=replacements, seq=2),
    ]


NEW = occurrence("rotated the bundle", "runbook", {"title": "TLS renewal"}, ["b4"], "resolved_weak")


@pytest.mark.parametrize(
    ("records", "problem"),
    [
        (one("delete", "false_positive", ["nope"], []), "target_not_live"),
        (one("delete", "false_positive", [], []), "wrong_number_of_targets_or_replacements"),
        (one("delete", "false_positive", ["e0", "e0"], []), "targets_invalid"),
        (one("delete", "false_positive", ["e0"], [NEW]), "wrong_number_of_targets_or_replacements"),
        (one("delete", "omitted_reference", ["e0"], []), "ruling_does_not_fit_action"),
        (one("add", "omitted_reference", ["e0"], [NEW]), "wrong_number_of_targets_or_replacements"),
        (one("add", "omitted_reference", [], []), "wrong_number_of_targets_or_replacements"),
        (one("add", "omitted_reference", [], [NEW, NEW]), "wrong_number_of_targets_or_replacements"),
        (one("change", "wrong_fields", ["e0", "e1"], [NEW]), "wrong_number_of_targets_or_replacements"),
        (one("split", "wrongly_merged", ["e0"], [NEW]), "wrong_number_of_targets_or_replacements"),
        (one("merge", "wrongly_split", ["e0"], [NEW]), "wrong_number_of_targets_or_replacements"),
        (one("erase", "false_positive", ["e0"], []), "action_invalid"),
        (one("delete", "false_positive", "e0", []), "targets_invalid"),
        (one("add", "omitted_reference", [], "x"), "replacements_invalid"),
    ],
)
def test_a_correction_that_cannot_be_applied_rejects_the_ledger(records: list[dict[str, Any]], problem: str) -> None:
    state = status(records)

    assert state.status == "rejected_incomplete" and state.problems == [f"correction:{problem}"]


def test_a_correction_cannot_target_something_an_earlier_one_removed() -> None:
    records = [make_extraction(INPUTS), delete_first(2), delete_first(3)]

    assert status(records).problems == ["correction:target_not_live"]


def test_a_change_that_changes_nothing_is_refused() -> None:
    same = _strip_id(original_occurrences()[0])

    assert status(one("change", "wrong_fields", ["e0"], [same])).problems == ["correction:change_is_a_no_op"]


def test_a_split_has_to_stay_inside_the_span_it_splits() -> None:
    outside = occurrence("rotated the bundle", "log", {"message": "x"}, ["b1"])
    second = occurrence("10:02:11", "log", {"message": "y"}, ["b1"])

    result = status(one("split", "wrongly_merged", ["e0"], [outside, second]))

    assert result.problems == ["correction:split_outside_target"]


def test_a_merge_has_to_cover_everything_it_merges() -> None:
    narrow = occurrence("10:02:11", "log", {"message": "x"}, ["b1"])

    assert status(one("merge", "wrongly_split", ["e0", "e2"], [narrow])).problems == [
        "correction:merge_does_not_cover_targets"
    ]


def test_correction_replacements_are_checked_like_any_occurrence() -> None:
    bad = occurrence("rotated the bundle", "deploy", {"sha": "not hex"}, ["b3"])

    assert status(one("add", "omitted_reference", [], [bad])).problems == ["correction:sha_invalid"]


def test_a_correction_before_the_extraction_is_refused() -> None:
    records = [delete_first(seq=1), make_extraction(INPUTS, seq=2)]

    assert status(records).problems == ["correction_before_extraction"]


def test_a_signoff_or_correction_with_no_extraction_is_refused() -> None:
    assert status([delete_first()]).problems == ["no_extraction"]


# --- duplicate identities -----------------------------------------------------------------------------------------


def test_repeating_a_record_id_or_a_sequence_number_is_refused() -> None:
    records = ledger()
    records[1]["record_id"] = records[0]["record_id"]
    assert status(records).problems == ["duplicate_record_id"]

    records = ledger()
    records[1]["seq"] = records[0]["seq"]
    assert status(records).problems == ["duplicate_seq"]


def test_the_same_reference_at_the_same_place_twice_is_refused() -> None:
    twin = _strip_id(original_occurrences()[2]) | {"occ_id": "e5"}
    records = [make_extraction(INPUTS, [*original_occurrences(), twin])]

    assert status(records).problems == ["inventory:duplicate_occurrence"]


def test_two_occurrences_sharing_an_id_are_refused() -> None:
    twice = [original_occurrences()[0], original_occurrences()[0] | {"start": 0, "end": 3}]

    assert status([make_extraction(INPUTS, twice)]).problems == ["extraction:duplicate_occurrence_id"]


def test_one_reference_cannot_carry_two_different_rulings() -> None:
    a = occurrence("a1b2c3d4", "deploy", {"sha": "a1b2c3d4"}, ["b3"], "resolved", occ_id="e0")
    b = occurrence("deploy", "deploy", {"sha": "a1b2c3d4"}, [], "unresolved", occ_id="e1")

    assert status([make_extraction(INPUTS, [a, b])]).problems == ["inventory:conflicting_rulings_for_one_reference"]


@pytest.mark.parametrize("bad", ["E0", "x1", "e", "e-1", "", 3])
def test_extraction_occurrence_ids_have_a_fixed_shape(bad: Any) -> None:
    occ = original_occurrences()[:1]
    occ[0]["occ_id"] = bad

    assert status([make_extraction(INPUTS, occ)]).status == "rejected_incomplete"


# --- replay across attempts ---------------------------------------------------------------------------------------


def test_a_ledger_copied_to_another_attempt_is_stale() -> None:
    state = status(ledger(), OTHER)

    assert state.status == "rejected_stale" and "attempt_id" in state.stale_fields


def test_a_ledger_whose_records_name_another_attempt_at_the_top_level_is_stale() -> None:
    records = ledger()
    for rec in records:
        rec["attempt_id"] = aid(2)

    state = status(records)

    assert state.status == "rejected_stale" and "attempt_id" in state.stale_fields


def test_a_signoff_lifted_from_another_attempts_ledger_is_stale() -> None:
    mine = [make_extraction(INPUTS)]
    theirs = ledger(inputs=OTHER)

    state = status([*mine, theirs[-1] | {"seq": 2, "record_id": f"{0xC0002:032x}"}])

    assert state.status == "rejected_stale" and "attempt_id" in state.stale_fields


def test_a_correction_lifted_from_another_attempt_is_stale() -> None:
    state = status(
        [
            make_extraction(INPUTS),
            make_correction(OTHER, "delete", ruling="false_positive", targets=["e0"], replacements=[], seq=2),
        ]
    )

    assert state.status == "rejected_stale" and "attempt_id" in state.stale_fields


# --- nothing from the text or the reviewer is echoed --------------------------------------------------------------


def test_problem_codes_never_repeat_reference_text_or_reviewer_words() -> None:
    bad = occurrence("a1b2c3d4", "deploy", {"sha": CANARY}, ["b3"])
    records = [
        make_extraction(INPUTS),
        make_correction(
            INPUTS,
            "add",
            ruling="omitted_reference",
            targets=[],
            replacements=[bad],
            seq=2,
            reason=CANARY,
            reviewer=CANARY,
        ),
    ]

    state = status(records)

    assert state.status == "rejected_incomplete"
    assert CANARY not in json.dumps([state.problems, state.stale_fields])


def test_stale_and_incomplete_states_carry_only_fixed_words() -> None:
    records = ledger()
    records[-1]["reviewer"] = CANARY
    records[-1]["binding"]["final_text_sha256"] = CANARY

    state = status(records)

    assert CANARY not in json.dumps([state.problems, state.stale_fields, state.status])


# --- building a sign-off --------------------------------------------------------------------------------------------


def test_signoff_binding_is_none_until_there_is_an_extraction_and_then_matches_the_ledger() -> None:
    assert audit.signoff_binding([], INPUTS) is None
    assert audit.signoff_binding([delete_first()], INPUTS) is None

    records = [make_extraction(INPUTS)]
    binding = audit.signoff_binding(records, INPUTS)
    assert binding is not None and set(binding) == set(audit.SIGNOFF_BINDING_FIELDS)
    assert binding["ledger_revision"] == 0


def test_signoff_binding_ignores_any_existing_signoffs() -> None:
    records = ledger()

    assert audit.signoff_binding(records, INPUTS) == audit.signoff_binding(records[:-1], INPUTS)


def test_inputs_with_a_malformed_delivered_block_are_a_programming_error_not_a_ledger_state() -> None:
    with pytest.raises(ValueError):
        audit.delivered_context_sha256([{"block_id": "b1", "kind": "log"}])


# --- the ledger file ----------------------------------------------------------------------------------------------


def write(path: Path, *records: Any) -> Path:
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n")
    return path


def test_a_ledger_file_is_grouped_by_attempt_in_the_order_written(tmp_path: Path) -> None:
    mine = ledger()
    theirs = [make_extraction(OTHER, seq=10)]
    path = write(tmp_path / "ledger.jsonl", *mine, *theirs)

    loaded = audit.load_ledger(path)

    assert list(loaded) == [INPUTS.attempt_id, OTHER.attempt_id]
    assert [r["seq"] for r in loaded[INPUTS.attempt_id]] == [r["seq"] for r in mine]
    assert audit.check_audit(loaded[INPUTS.attempt_id], INPUTS).status == "complete"


def test_an_incomplete_record_is_kept_by_the_loader_and_rejected_at_audit_time(tmp_path: Path) -> None:
    records = ledger()
    del records[-1]["reviewer"]
    loaded = audit.load_ledger(write(tmp_path / "l.jsonl", *records))

    assert audit.check_audit(loaded[INPUTS.attempt_id], INPUTS).status == "rejected_incomplete"


@pytest.mark.parametrize(
    "lines",
    [
        ["not json"],
        ["[1, 2]"],
        [json.dumps({"record_id": "abc", "seq": 1, "attempt_id": aid(1), "record_type": "signoff"})],
        [json.dumps({"record_id": aid(5), "seq": 1, "attempt_id": "abc", "record_type": "signoff"})],
        [json.dumps({"record_id": aid(5), "seq": 1, "attempt_id": aid(1), "record_type": "note"})],
        [json.dumps({"record_id": aid(5), "seq": 0, "attempt_id": aid(1), "record_type": "signoff"})],
        [json.dumps({"record_id": aid(5), "seq": True, "attempt_id": aid(1), "record_type": "signoff"})],
        [
            json.dumps({"record_id": aid(5), "seq": 1, "attempt_id": aid(1), "record_type": "signoff"}),
            json.dumps({"record_id": aid(5), "seq": 2, "attempt_id": aid(1), "record_type": "signoff"}),
        ],
        [
            json.dumps({"record_id": aid(5), "seq": 2, "attempt_id": aid(1), "record_type": "signoff"}),
            json.dumps({"record_id": aid(6), "seq": 2, "attempt_id": aid(1), "record_type": "signoff"}),
        ],
        [
            json.dumps({"record_id": aid(5), "seq": 3, "attempt_id": aid(1), "record_type": "signoff"}),
            json.dumps({"record_id": aid(6), "seq": 2, "attempt_id": aid(1), "record_type": "signoff"}),
        ],
    ],
)
def test_a_ledger_file_that_cannot_be_trusted_is_refused(tmp_path: Path, lines: list[str]) -> None:
    with pytest.raises(audit.LedgerFileError):
        audit.load_ledger(write(tmp_path / "l.jsonl", *lines))


def test_an_unreadable_or_non_utf8_ledger_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(audit.LedgerFileError):
        audit.load_ledger(tmp_path / "missing.jsonl")
    binary = tmp_path / "b.jsonl"
    binary.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(audit.LedgerFileError):
        audit.load_ledger(binary)


def test_ledger_file_errors_never_repeat_the_bad_content(tmp_path: Path) -> None:
    with pytest.raises(audit.LedgerFileError) as caught:
        audit.load_ledger(write(tmp_path / "l.jsonl", CANARY + " not json"))

    assert CANARY not in str(caught.value)


# --- evaluator only -----------------------------------------------------------------------------------------------


def test_the_ledger_module_imports_nothing_from_the_runtime() -> None:
    source = Path(audit.__file__).read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert imported <= {
        "__future__",
        "hashlib",
        "json",
        "re",
        "dataclasses",
        "datetime",
        "pathlib",
        "typing",
        "evaluator",
    }
    assert "app" not in imported


def test_nothing_in_the_runtime_refers_to_the_evaluator() -> None:
    app_dir = Path(audit.__file__).resolve().parents[1] / "app"
    offenders = [p.name for p in app_dir.rglob("*.py") if "evaluator" in p.read_text(encoding="utf-8", errors="ignore")]

    assert offenders == []


# --- ordering against the extraction, and strict binding types ----------------------------------------------------


def test_a_signoff_written_before_the_extraction_is_stale_even_with_no_corrections() -> None:
    extraction = make_extraction(INPUTS, seq=2)
    early = make_signoff(INPUTS, [extraction], seq=1)

    state = status([extraction, early])

    assert state.status == "rejected_stale" and "ledger_revision" in state.stale_fields
    assert state.corrected_inventory is None


def test_a_signoff_written_before_the_extraction_loads_and_is_still_not_complete(tmp_path: Path) -> None:
    extraction = make_extraction(INPUTS, seq=2)
    early = make_signoff(INPUTS, [extraction], seq=1)
    # Sequence numbers increase in file order, so the loader accepts this file. The audit must not.
    loaded = audit.load_ledger(write(tmp_path / "l.jsonl", early, extraction))

    state = audit.check_audit(loaded[INPUTS.attempt_id], INPUTS)

    assert [r["record_type"] for r in loaded[INPUTS.attempt_id]] == ["signoff", "extraction"]
    assert state.status == "rejected_stale" and "ledger_revision" in state.stale_fields
    assert state.corrected_inventory is None


@pytest.mark.parametrize(
    ("name", "wrong"),
    [
        ("key_version", True),
        ("key_version", 1.0),
        ("keys_version", ["k1"]),
        ("attempt_id", None),
    ],
)
def test_binding_values_are_compared_with_their_types_not_only_their_values(name: str, wrong: Any) -> None:
    records = ledger()
    records[-1]["binding"][name] = wrong

    state = status(records)

    assert state.status == "rejected_stale" and name in state.stale_fields


@pytest.mark.parametrize("wrong", [False, 0.0, -1, "0", None])
def test_a_ledger_revision_that_is_not_a_real_integer_is_rejected_before_staleness(wrong: Any) -> None:
    records = ledger()
    records[-1]["binding"]["ledger_revision"] = wrong

    state = status(records)

    assert state.status == "rejected_incomplete" and "signoff:binding_value_invalid" in state.problems


# --- the inventory hash is what the sign-off vouches for ----------------------------------------------------------


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (0, {"resolution": "resolved"}),
        (2, {"resolution": "unresolved", "block_ids": []}),
        (2, {"resolution": "unresolved_ambiguous"}),
        (2, {"fields": {"sha": "a1b2c3d5"}}),
        (1, {"fields": {"metric": "handshake_errors", "value": "5"}}),
        (0, {"start": span_of("10:02:11")[0] + 1}),
        (0, {"end": span_of("10:02:11")[1] - 1}),
    ],
)
def test_changing_a_valid_inventory_after_it_was_signed_makes_the_signoff_stale(
    index: int, change: dict[str, Any]
) -> None:
    records = ledger()
    assert status(records).status == "complete"
    records[0]["occurrences"][index].update(change)

    state = status(records)

    # Still a perfectly valid inventory, so only the sign-off's own hash can notice it moved.
    assert state.status == "rejected_stale" and state.stale_fields == ["corrected_inventory_sha256"]
    assert state.corrected_inventory is None


def test_the_inventory_hash_changes_with_every_part_of_an_occurrence() -> None:
    base = status([make_extraction(INPUTS)]).corrected_inventory_sha256
    seen = {base}
    for index, change in [
        (0, {"resolution": "resolved"}),
        (2, {"fields": {"sha": "a1b2c3d5"}}),
        (0, {"start": span_of("10:02:11")[0] + 1}),
        (0, {"end": span_of("10:02:11")[1] - 1}),
    ]:
        occurrences = original_occurrences()
        occurrences[index].update(change)
        seen.add(status([make_extraction(INPUTS, occurrences)]).corrected_inventory_sha256)

    assert len(seen) == 5 and None not in seen


def test_an_id_a_correction_gave_can_be_targeted_by_the_next_correction() -> None:
    new = occurrence("rotated the bundle", "runbook", {"title": "TLS renewal"}, ["b4"], "resolved_weak")
    add = make_correction(INPUTS, "add", ruling="omitted_reference", targets=[], replacements=[new], seq=2)
    remove = make_correction(
        INPUTS, "delete", ruling="false_positive", targets=[f"{add['record_id']}.0"], replacements=[], seq=3
    )

    assert rows(corrected(add, remove)) == [LOG_ROW, METRIC_ROW, DEPLOY_ROW]


def ambiguous_deploy(block_ids: list[str]) -> list[dict[str, Any]]:
    """A ledger whose deploy is unresolved_ambiguous, a ruling that allows any block list, so block ids can be
    changed without touching the resolution."""
    occurrences = original_occurrences()
    occurrences[2].update({"resolution": "unresolved_ambiguous", "block_ids": block_ids})
    return occurrences


def test_the_inventory_hash_changes_with_block_ids_alone() -> None:
    with_block = status([make_extraction(INPUTS, ambiguous_deploy(["b3"]))])
    without = status([make_extraction(INPUTS, ambiguous_deploy([]))])

    assert with_block.status == without.status == "pending"
    assert with_block.corrected_inventory_sha256 != without.corrected_inventory_sha256


def test_changing_only_the_block_ids_after_signing_makes_the_signoff_stale() -> None:
    records = [make_extraction(INPUTS, ambiguous_deploy(["b3"]))]
    records.append(make_signoff(INPUTS, records, seq=2))
    assert status(records).status == "complete"
    records[0]["occurrences"][2]["block_ids"] = []

    state = status(records)

    assert state.status == "rejected_stale" and state.stale_fields == ["corrected_inventory_sha256"]


def test_a_reference_kind_is_fixed_by_its_fields_so_the_hash_cannot_miss_a_kind_change() -> None:
    # Every kind has its own set of field names. The hash covers the canonical fields, so changing the kind
    # changes the hashed content: no two kinds can share a canonical form. If a kind ever shared a field set with
    # another, the hash would need the kind itself, and this test is the one that would say so.
    samples = {
        "log": {"message": "m"},
        "metric": {"metric": "m"},
        "deploy": {"sha": "a1b2c3d"},
        "runbook": {"title": "t"},
        "evidence_id": {"evidence_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12},
    }
    keysets = [frozenset(audit.canonical_fields(kind, fields)) for kind, fields in samples.items()]

    assert len(set(keysets)) == len(keysets) == len(audit.KINDS)
