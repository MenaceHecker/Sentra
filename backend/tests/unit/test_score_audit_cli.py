"""Citation audit packets and the audit command (docs/decision-log.md D-3, docs/TASKS.md item 13).

Synthetic keys, records and ledgers in temporary directories only. The packets have to carry everything a person
needs to audit a hypothesis, nothing that would anchor or leak, and the command has to refuse anything the ledger
(evaluator/score_audit.py) would reject, without writing a byte.
"""

import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from evaluator import score as cli
from evaluator import score_audit as audit
from evaluator import score_citations as cites
from evaluator import score_text as text_rules

from tests.scoring_support import (
    ALL_BLOCKS,
    CANARY,
    aid,
    audit_inputs,
    finished,
    good_attempt,
    investigation,
    key_for,
    model_call,
    started,
    write_keys,
    write_sweep,
)

WORDS = "reviewer-words-zq9canary"
SUMMARY = (
    "The certificate expired at 10:02:11 and deploy a1b2c3d4 rotated it. "
    "See metric handshake_errors from 10:00 to 10:10."
)
REASONING = "Mode B agents agree. Runbook TLS renewal lines 15-20 apply."


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    out = tmp_path / "out"
    out.mkdir()
    return {
        "root": tmp_path,
        "keys": write_keys(tmp_path / "evaluator-private"),
        "out": out,
        "ledger": tmp_path / "ledger.jsonl",
    }


def attempt(n: int = 1, summary: str = SUMMARY, reasoning: str = REASONING, **kwargs: Any) -> Any:
    return good_attempt(n, inv=investigation(summary, reasoning, **kwargs))


def failed_attempt(n: int, summary: str, **kwargs: Any) -> Any:
    return (
        started(aid(n), "checkout-500s"),
        finished(aid(n), "checkout-500s", status="investigation_failed", inv=investigation(summary, **kwargs)),
    )


def score(world: dict[str, Path], attempts: list[Any], name: str = "s1") -> Path:
    for old in list(world["out"].iterdir()):
        old.unlink()
    records = write_sweep(world["root"] / "records", name, attempts)
    code = cli.main(
        ["run", "--records", str(records), "--out-dir", str(world["out"]), "--evaluator-dir", str(world["keys"])]
    )
    assert code == 0
    return next(p for p in world["out"].iterdir() if p.name.endswith(".citation-audit.json"))


def items(packets: Path) -> dict[str, Any]:
    return {i["attempt_id"]: i for i in json.loads(packets.read_text())["items"]}


def run_audit(world: dict[str, Path], packets: Path, attempt_id: str, *args: str) -> int:
    return cli.main(
        ["audit", "--ledger", str(world["ledger"]), "--packets", str(packets), "--attempt", attempt_id, *args]
    )


def lines(world: dict[str, Path]) -> list[dict[str, Any]]:
    path = world["ledger"]
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def state(world: dict[str, Path], packets: Path, attempt_id: str) -> audit.AuditState:
    item = items(packets)[attempt_id]
    grouped = audit.load_ledger(world["ledger"] if world["ledger"].exists() else None)
    return audit.check_audit(grouped.get(attempt_id, []), audit.AuditBasis.from_dict(item["basis"]))


def correction_args(
    action: str, ruling: str, targets: list[str], replacements: list[dict[str, Any]], **extra: str
) -> list[str]:
    out = [
        "--action",
        action,
        "--reviewer",
        extra.get("reviewer", "auditor-1"),
        "--ruling",
        ruling,
        "--reason",
        extra.get("reason", "checked the evidence"),
    ]
    if targets:
        out += ["--target", *targets]
    for r in replacements:
        out += ["--replacement", json.dumps(r)]
    return out


# --- the packet -----------------------------------------------------------------------------------------------------


def test_every_hypothesis_gets_an_audit_packet_including_text_from_a_failed_run(world: dict[str, Path]) -> None:
    packets = score(
        world,
        [
            attempt(1),
            failed_attempt(2, "The certificate expired, see deploy a1b2c3d4."),
            attempt(3, "No references here.", ""),
        ],
    )

    found = items(packets)

    assert set(found) == {aid(1), aid(2), aid(3)}
    assert found[aid(2)]["provisional_inventory"] and found[aid(3)]["provisional_inventory"] == []


def test_a_run_with_no_final_text_has_nothing_to_audit(world: dict[str, Path]) -> None:
    empty = (
        started(aid(2), "checkout-500s"),
        finished(aid(2), "checkout-500s", status="investigation_failed", inv=None),
    )

    packets = score(world, [attempt(1), empty])

    assert set(items(packets)) == {aid(1)}


def test_the_packet_holds_the_complete_anonymized_text_and_every_delivered_block(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    item = items(packets)[aid(1)]

    assert item["review_text"] == text_rules.anonymize(f"{SUMMARY}\n{REASONING}")[0]
    assert "Mode B" not in item["review_text"] and "agents" not in item["review_text"]
    delivered = item["delivered_context"]
    assert delivered["available"] is True and [b["kind"] for b in delivered["blocks"]] == [
        "log",
        "metric",
        "deploy",
        "runbook",
    ]
    assert all(b["text"] for b in delivered["blocks"])


def test_every_block_delivered_is_listed_not_a_selection(world: dict[str, Path]) -> None:
    extra = "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Rotation  LINES: 10-40\n  Mode C crew text"
    packets = score(world, [attempt(1, blocks=[*ALL_BLOCKS, extra])])

    blocks = items(packets)[aid(1)]["delivered_context"]["blocks"]

    assert [b["kind"] for b in blocks].count("runbook") == 2
    assert "Mode C" not in json.dumps(blocks) and "crew" not in json.dumps(blocks)


def test_the_inventory_is_written_in_the_ledgers_own_format_with_the_automatic_status_beside_it(
    world: dict[str, Path],
) -> None:
    packets = score(world, [attempt(1)])
    inventory = items(packets)[aid(1)]["provisional_inventory"]

    assert [o["kind"] for o in inventory] == ["deploy", "metric", "runbook"]
    assert [o["occ_id"] for o in inventory] == ["e0", "e1", "e2"]
    for occ in inventory:
        assert set(occ) == {"occ_id", "start", "end", "kind", "fields", "block_ids", "resolution", "automatic"}
        assert occ["automatic"]["status"] in ("resolved", "resolved-weak", "unresolved", "ambiguous", "unverifiable")
    assert {tuple(o["fields"]) for o in inventory if o["kind"] == "metric"} == {("metric", "value", "window")}


def test_passes_failures_and_weak_matches_are_all_in_the_inventory(world: dict[str, Path]) -> None:
    text = 'The deploy deadbeef1 broke it. The log says "upstream handshake failed". Deploy a1b2c3d4 is fine.'
    packets = score(world, [attempt(1, text, "")])
    inventory = items(packets)[aid(1)]["provisional_inventory"]

    by_status = {o["automatic"]["status"] for o in inventory}
    resolutions = {o["resolution"] for o in inventory}

    assert {"resolved", "resolved-weak", "unresolved"} <= by_status
    assert {"resolved", "resolved_weak", "unresolved"} <= resolutions
    for o in inventory:
        assert audit.try_canonical_fields(o["kind"], o["fields"]) == o["fields"]


def test_a_reference_the_rules_could_not_classify_is_listed_as_a_candidate(world: dict[str, Path]) -> None:
    text = "Evidence 123e4567-e89b-12d3-a456-426614174000 shows the certificate expired."
    packets = score(world, [attempt(1, text, "")])
    item = items(packets)[aid(1)]

    candidates = item["unclassified_candidates"]

    assert candidates and set(candidates[0]) == {"sentence", "span", "reason"}
    assert item["review_text"][candidates[0]["span"][0] : candidates[0]["span"][1]] == candidates[0]["sentence"]


def test_spans_point_at_the_sentence_in_the_anonymized_review_text(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    item = items(packets)[aid(1)]

    for occ in item["provisional_inventory"]:
        assert 0 <= occ["start"] < occ["end"] <= len(item["review_text"])
        assert occ["automatic"]["sentence"] == item["review_text"][occ["start"] : occ["end"]]


def test_a_packet_carries_no_key_content_no_mode_metadata_and_no_verdict(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    text = packets.read_text()
    item = items(packets)[aid(1)]

    assert (
        CANARY not in text
        and "forbidden" not in text
        and "true_cause" not in text
        and "rubric_requirements" not in text
    )
    assert "memory leak" not in text and "bad deploy" not in text
    for banned in ("sweep_id", "rerun_of", '"status"', "grade", "needs-review", "provisional_vs"):
        assert banned not in json.dumps({k: v for k, v in item.items() if k != "provisional_inventory"})
    assert "Critic" not in text and "Mode B" not in text


def test_the_binding_is_hashes_and_versions_only_and_matches_the_real_inputs(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    item = items(packets)[aid(1)]
    basis = audit.AuditBasis.from_dict(item["basis"])

    text = f"{SUMMARY}\n{REASONING}"
    expected = audit_inputs(
        aid(1),
        final_text=text,
        review_text=text_rules.anonymize(text)[0],
        delivered=[
            {"block_id": b["block_id"], "kind": b["kind"], "text": raw}
            for b, raw in zip(item["delivered_context"]["blocks"], _raw_blocks(), strict=True)
        ],
    ).basis()
    assert basis.key_content_sha256 == expected.key_content_sha256
    assert (basis.key_version, basis.keys_version, basis.rubric_version) == (1, "k1", "r1")
    assert (
        basis.final_text_sha256 == expected.final_text_sha256
        and basis.review_text_sha256 == expected.review_text_sha256
    )
    assert basis.review_text_len == len(item["review_text"])
    assert CANARY not in json.dumps(item["basis"])


def _raw_blocks() -> list[str]:
    parsed = []
    for raw in ALL_BLOCKS:
        parsed += [raw]
    return parsed


def test_a_context_that_was_never_captured_is_explicit_and_every_reference_is_unavailable(
    world: dict[str, Path],
) -> None:
    blind = good_attempt(1, inv=investigation(SUMMARY, REASONING, calls=[model_call(1, context=False)]))
    packets = score(world, [blind])
    item = items(packets)[aid(1)]

    assert item["delivered_context"]["available"] is False and item["delivered_context"]["blocks"] == []
    assert item["provisional_inventory"]
    assert {o["resolution"] for o in item["provisional_inventory"]} == {"unavailable"}
    assert {o["block_ids"] and 1 or 0 for o in item["provisional_inventory"]} == {0}
    assert audit.AuditBasis.from_dict(item["basis"]).delivered_kinds is None


def test_packet_order_and_content_do_not_depend_on_the_order_of_the_records(world: dict[str, Path]) -> None:
    first = items(score(world, [attempt(1), attempt(2)]))
    second = items(score(world, [attempt(2), attempt(1)], name="s2"))

    assert first == second


# --- the audit command: a whole audit, step by step ---------------------------------------------------------------


def test_begin_records_the_scorers_inventory_unchanged_and_the_audit_stays_pending(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    item = items(packets)[aid(1)]

    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1") == 0

    (record,) = lines(world)
    assert record["record_type"] == "extraction"
    assert record["occurrences"] == [
        {k: v for k, v in o.items() if k != "automatic"} for o in item["provisional_inventory"]
    ]
    got = state(world, packets, aid(1))
    assert got.status == "pending" and got.problems == ["no_signoff"] and got.corrected_inventory is None


def test_an_unchanged_inventory_is_complete_only_after_an_explicit_signoff(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1")
    assert state(world, packets, aid(1)).status == "pending"

    assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "auditor-1") == 0

    done = state(world, packets, aid(1))
    assert done.status == "complete" and done.distinct is not None and len(done.distinct) == 3


def test_an_empty_inventory_can_be_explicitly_signed(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1, "Nothing is cited here at all.", "")])
    assert items(packets)[aid(1)]["provisional_inventory"] == []

    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1") == 0
    assert state(world, packets, aid(1)).status == "pending"
    assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "auditor-1") == 0

    done = state(world, packets, aid(1))
    assert done.status == "complete" and done.corrected_inventory == [] and done.distinct == []


def test_text_from_a_failed_run_is_audited_like_any_other(world: dict[str, Path]) -> None:
    packets = score(world, [failed_attempt(1, "The certificate expired, see deploy a1b2c3d4.")])

    for step in ("begin", "signoff"):
        assert run_audit(world, packets, aid(1), "--action", step, "--reviewer", "auditor-1") == 0

    assert state(world, packets, aid(1)).status == "complete"


def test_a_context_never_captured_can_be_audited_and_every_reference_stays_unavailable(world: dict[str, Path]) -> None:
    blind = good_attempt(1, inv=investigation(SUMMARY, REASONING, calls=[model_call(1, context=False)]))
    packets = score(world, [blind])

    for step in ("begin", "signoff"):
        assert run_audit(world, packets, aid(1), "--action", step, "--reviewer", "auditor-1") == 0

    done = state(world, packets, aid(1))
    assert done.status == "complete" and {o["resolution"] for o in done.corrected_inventory or []} == {"unavailable"}


def begun(world: dict[str, Path], attempts: list[Any] | None = None) -> Path:
    packets = score(world, attempts or [attempt(1)])
    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1") == 0
    return packets


def plain(inventory: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """An inventory without its generated ids, so what a reviewer meant can be compared exactly."""
    return [{k: v for k, v in o.items() if k not in ("occ_id", "reference_id")} for o in inventory or []]


def packet_inventory(packets: Path) -> list[dict[str, Any]]:
    return [
        {k: v for k, v in o.items() if k not in ("automatic", "occ_id")}
        for o in items(packets)[aid(1)]["provisional_inventory"]
    ]


def by_position(inventory: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(inventory, key=lambda o: (o["start"], o["end"]))


def last_record(world: dict[str, Path]) -> dict[str, Any]:
    return lines(world)[-1]


def test_a_deletion_removes_a_false_positive_and_invalidates_nothing_until_signed(world: dict[str, Path]) -> None:
    packets = begun(world)
    original = packet_inventory(packets)

    args = correction_args("delete", "false_positive", ["e1"], [], reviewer="rev-delete", reason="why-delete")
    assert run_audit(world, packets, aid(1), *args) == 0

    record = last_record(world)
    assert record["record_type"] == "correction" and record["seq"] == 2
    assert (record["action"], record["ruling"], record["targets"], record["replacements"]) == (
        "delete",
        "false_positive",
        ["e1"],
        [],
    )
    assert (record["reason"], record["reviewer"]) == ("why-delete", "rev-delete")
    assert record["binding"] == audit.expected_input_binding(
        audit.AuditBasis.from_dict(items(packets)[aid(1)]["basis"])
    )
    got = state(world, packets, aid(1))
    assert got.status == "pending" and got.problems == ["no_signoff"]
    assert plain(got.working_inventory) == [original[0], original[2]]
    assert [o["occ_id"] for o in got.working_inventory or []] == ["e0", "e2"]


def test_an_addition_adds_an_omitted_reference(world: dict[str, Path]) -> None:
    packets = begun(world)
    original = packet_inventory(packets)
    review_text = items(packets)[aid(1)]["review_text"]
    start = review_text.index("10:02:11")
    new = {
        "start": start,
        "end": start + 8,
        "kind": "log",
        "fields": {"timestamp": "10:02:11", "message": None},
        "block_ids": ["b1"],
        "resolution": "resolved_weak",
    }

    assert (
        run_audit(
            world,
            packets,
            aid(1),
            *correction_args("add", "omitted_reference", [], [new], reviewer="rev-add", reason="why-add"),
        )
        == 0
    )
    assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "rev-sign") == 0

    added = lines(world)[1]
    assert (added["action"], added["ruling"], added["targets"]) == ("add", "omitted_reference", [])
    assert added["replacements"] == [new]
    assert (added["reviewer"], added["reason"]) == ("rev-add", "why-add")
    assert lines(world)[-1]["reviewer"] == "rev-sign"
    done = state(world, packets, aid(1))
    assert done.status == "complete"
    assert plain(done.corrected_inventory) == [*original, new]
    assert [o["occ_id"] for o in done.corrected_inventory or []][:3] == ["e0", "e1", "e2"]


def test_a_field_change_replaces_a_reference(world: dict[str, Path]) -> None:
    packets = begun(world)
    original = packet_inventory(packets)
    changed = {k: original[0][k] for k in ("start", "end", "kind", "block_ids")} | {
        "fields": {"sha": "a1b2c3d4", "version": "v2"},
        "resolution": "unresolved_ambiguous",
    }

    assert (
        run_audit(
            world,
            packets,
            aid(1),
            *correction_args("change", "wrong_fields", ["e0"], [changed], reviewer="rev-change", reason="why-change"),
        )
        == 0
    )

    record = last_record(world)
    assert (record["action"], record["ruling"], record["targets"]) == ("change", "wrong_fields", ["e0"])
    assert record["replacements"] == [changed]
    assert (record["reviewer"], record["reason"]) == ("rev-change", "why-change")
    got = state(world, packets, aid(1))
    assert got.status == "pending"
    assert by_position(plain(got.working_inventory)) == by_position([changed, original[1], original[2]])
    assert {o["occ_id"] for o in got.working_inventory or []} >= {"e1", "e2"}
    assert "e0" not in {o["occ_id"] for o in got.working_inventory or []}


def test_a_merge_then_a_split_go_through_the_command_with_exact_results(world: dict[str, Path]) -> None:
    packets = begun(world)
    original = packet_inventory(packets)
    cover = {
        "start": 0,
        "end": original[1]["end"],
        "kind": "deploy",
        "fields": {"sha": "a1b2c3d4", "version": None},
        "block_ids": ["b3"],
        "resolution": "resolved",
    }

    assert (
        run_audit(
            world,
            packets,
            aid(1),
            *correction_args("merge", "wrongly_split", ["e0", "e1"], [cover], reviewer="rev-merge", reason="why-merge"),
        )
        == 0
    )

    merge = last_record(world)
    assert (merge["action"], merge["ruling"], merge["targets"], merge["replacements"]) == (
        "merge",
        "wrongly_split",
        ["e0", "e1"],
        [cover],
    )
    assert (merge["reviewer"], merge["reason"]) == ("rev-merge", "why-merge")
    merged = state(world, packets, aid(1)).working_inventory or []
    assert by_position(plain(merged)) == by_position([cover, original[2]])
    assert "e2" in {o["occ_id"] for o in merged} and not {"e0", "e1"} & {o["occ_id"] for o in merged}
    new_id = next(o["occ_id"] for o in merged if o["occ_id"] != "e2")

    halves = [
        {**cover, "start": 0, "end": 10},
        {
            **cover,
            "start": 11,
            "end": 20,
            "fields": {"sha": "a1b2c3d5", "version": None},
            "block_ids": [],
            "resolution": "unresolved",
        },
    ]
    assert (
        run_audit(
            world,
            packets,
            aid(1),
            *correction_args("split", "wrongly_merged", [new_id], halves, reviewer="rev-split", reason="why-split"),
        )
        == 0
    )

    split = last_record(world)
    assert (split["action"], split["targets"], split["replacements"]) == ("split", [new_id], halves)
    assert (split["reviewer"], split["reason"]) == ("rev-split", "why-split")
    got = state(world, packets, aid(1))
    assert got.status == "pending"
    assert by_position(plain(got.working_inventory)) == by_position([*halves, original[2]])
    assert "e2" in {o["occ_id"] for o in got.working_inventory or []}


def test_a_correction_after_a_signoff_makes_it_stale_and_a_new_signoff_completes_it(world: dict[str, Path]) -> None:
    packets = begun(world)
    run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "auditor-1")
    assert state(world, packets, aid(1)).status == "complete"

    run_audit(world, packets, aid(1), *correction_args("delete", "false_positive", ["e1"], []))
    after = state(world, packets, aid(1))
    assert after.status == "rejected_stale" and "ledger_revision" in after.stale_fields

    run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "auditor-1")
    assert state(world, packets, aid(1)).status == "complete"


def test_status_reports_where_an_audit_stands_and_writes_nothing(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = begun(world)
    before = world["ledger"].read_bytes()
    capsys.readouterr()

    assert run_audit(world, packets, aid(1), "--action", "status") == 0

    out = capsys.readouterr().out
    assert "pending" in out and "no_signoff" in out and "3 reference(s)" in out
    assert world["ledger"].read_bytes() == before


def test_status_with_no_ledger_yet_is_pending_and_creates_no_file(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1)])
    capsys.readouterr()

    assert run_audit(world, packets, aid(1), "--action", "status") == 0

    assert "no_records" in capsys.readouterr().out and not world["ledger"].exists()


def test_a_ledger_made_for_other_text_is_stale_against_the_new_packet(world: dict[str, Path]) -> None:
    old = begun(world)
    run_audit(world, old, aid(1), "--action", "signoff", "--reviewer", "auditor-1")

    new = score(world, [attempt(1, SUMMARY + " It also hit deploy a1b2c3d4 twice.")], name="s2")

    got = state(world, new, aid(1))
    assert got.status == "rejected_stale" and {"final_text_sha256", "review_text_sha256"} <= set(got.stale_fields)


# --- the command refuses what the ledger would reject, and writes nothing -----------------------------------------


def refused(world: dict[str, Path], packets: Path, *args: str, attempt_id: str = aid(1)) -> None:
    before = world["ledger"].read_bytes() if world["ledger"].exists() else None
    assert run_audit(world, packets, attempt_id, *args) != 0
    assert (world["ledger"].read_bytes() if world["ledger"].exists() else None) == before


def test_a_correction_with_no_audit_begun_is_refused(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])

    refused(world, packets, *correction_args("delete", "false_positive", ["e0"], []))
    refused(world, packets, "--action", "signoff", "--reviewer", "auditor-1")
    assert not world["ledger"].exists()


def test_beginning_twice_is_refused(world: dict[str, Path]) -> None:
    packets = begun(world)

    refused(world, packets, "--action", "begin", "--reviewer", "auditor-1")


@pytest.mark.parametrize(
    "args",
    [
        ["--action", "delete", "--reviewer", "a", "--ruling", "false_positive", "--target", "e0", "--reason", "  "],
        ["--action", "delete", "--reviewer", "a", "--ruling", "false_positive", "--target", "e0"],
        ["--action", "delete", "--reviewer", "  ", "--ruling", "false_positive", "--target", "e0", "--reason", "x"],
        ["--action", "delete", "--ruling", "false_positive", "--target", "e0", "--reason", "x"],
        ["--action", "delete", "--reviewer", "a", "--target", "e0", "--reason", "x"],
        ["--action", "delete", "--reviewer", "a", "--ruling", "omitted_reference", "--target", "e0", "--reason", "x"],
        ["--action", "delete", "--reviewer", "a", "--ruling", "false_positive", "--target", "nope", "--reason", "x"],
        ["--action", "delete", "--reviewer", "a", "--ruling", "false_positive", "--reason", "x"],
        [
            "--action",
            "delete",
            "--reviewer",
            "a",
            "--ruling",
            "false_positive",
            "--target",
            "e0",
            "--reason",
            "x",
            "--replacement",
            "{}",
        ],
        [
            "--action",
            "add",
            "--reviewer",
            "a",
            "--ruling",
            "omitted_reference",
            "--reason",
            "x",
            "--replacement",
            "not json",
        ],
        [
            "--action",
            "add",
            "--reviewer",
            "a",
            "--ruling",
            "omitted_reference",
            "--reason",
            "x",
            "--replacement",
            '{"start": 0}',
        ],
        ["--action", "signoff", "--reviewer", "a", "--reason", "not allowed"],
        ["--action", "signoff", "--reviewer", "a", "--target", "e0"],
        ["--action", "signoff"],
    ],
)
def test_an_incomplete_or_invalid_step_is_refused_and_nothing_is_written(
    world: dict[str, Path], args: list[str]
) -> None:
    packets = begun(world)

    refused(world, packets, *args)


def test_a_replacement_the_ledger_would_reject_is_refused(world: dict[str, Path]) -> None:
    packets = begun(world)
    good = {
        "start": 0,
        "end": 5,
        "kind": "deploy",
        "fields": {"sha": "a1b2c3d4"},
        "block_ids": ["b3"],
        "resolution": "resolved",
    }
    bad_values = [
        good | {"end": 10_000},
        good | {"start": 5},
        good | {"fields": {"sha": "not hex"}},
        good | {"kind": "diagram"},
        good | {"block_ids": ["b9"]},
        good | {"block_ids": ["b1"]},
        good | {"resolution": "unavailable"},
        good | {"extra": 1},
    ]

    for bad in bad_values:
        refused(world, packets, *correction_args("add", "omitted_reference", [], [bad]))
    assert [r["record_type"] for r in lines(world)] == ["extraction"]


def test_an_unknown_attempt_or_a_malformed_id_is_refused(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])

    refused(world, packets, "--action", "begin", "--reviewer", "a", attempt_id=aid(9))
    refused(world, packets, "--action", "begin", "--reviewer", "a", attempt_id="abc")
    assert not world["ledger"].exists()


def test_a_packet_with_a_tampered_binding_is_refused(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    data = json.loads(packets.read_text())
    data["items"][0]["basis"]["key_content_sha256"] = "not a hash"
    packets.write_text(json.dumps(data))

    refused(world, packets, "--action", "begin", "--reviewer", "a")

    data["items"][0]["basis"]["key_content_sha256"] = "0" * 64
    data["items"][0]["basis"]["attempt_id"] = aid(2)
    packets.write_text(json.dumps(data))
    refused(world, packets, "--action", "begin", "--reviewer", "a")


def test_an_unknown_action_is_refused_by_the_parser(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])

    with pytest.raises(SystemExit) as caught:
        run_audit(world, packets, aid(1), "--action", "erase", "--reviewer", "a")

    assert caught.value.code == 2


# --- findings from review ---------------------------------------------------------------------------------------


def rewrite(packets: Path, change: Any) -> None:
    data = json.loads(packets.read_text())
    change(data)
    packets.write_text(json.dumps(data))


def test_a_replaced_review_text_is_refused_even_if_the_binding_is_untouched(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    rewrite(
        packets, lambda d: d["items"][0].update(review_text=d["items"][0]["review_text"].replace("expired", "expirex"))
    )
    refused(world, packets, "--action", "begin", "--reviewer", "a")

    # The edit above keeps the length, so only the hash can catch it. Here the text is untouched and the recorded
    # length is wrong, so only the length can catch it.
    packets = score(world, [attempt(1)], name="s2")
    rewrite(
        packets, lambda d: d["items"][0]["basis"].update(review_text_len=d["items"][0]["basis"]["review_text_len"] + 1)
    )
    refused(world, packets, "--action", "begin", "--reviewer", "a")
    assert not world["ledger"].exists()


def displayed_hash(data: Any, blocks: Any) -> str:
    context = data["items"][0]["delivered_context"]
    return cli._displayed_hash(blocks, context["counted_calls"], context["calls_with_context"])


def test_context_metadata_is_bound_and_unknown_keys_are_refused(world: dict[str, Path]) -> None:
    def note(d: Any) -> None:
        d["items"][0]["delivered_context"]["note"] = "Mode B: all references verified"

    def counted(d: Any) -> None:
        d["items"][0]["delivered_context"]["counted_calls"] += 1

    def with_context(d: Any) -> None:
        d["items"][0]["delivered_context"]["calls_with_context"] += 1

    def bad_count(d: Any) -> None:
        d["items"][0]["delivered_context"]["counted_calls"] = True

    def negative(d: Any) -> None:
        d["items"][0]["delivered_context"]["calls_with_context"] = -1

    def missing(d: Any) -> None:
        del d["items"][0]["delivered_context"]["counted_calls"]

    for n, change in enumerate([note, counted, with_context, bad_count, negative, missing]):
        packets = score(world, [attempt(1)], name=f"m{n}")
        rewrite(packets, change)
        refused(world, packets, "--action", "begin", "--reviewer", "a")
    assert not world["ledger"].exists()


@pytest.mark.parametrize(
    "bad",
    [[], {}, None, 3, True, ["b1"]],
)
def test_malformed_block_values_get_a_sanitized_refusal_not_a_traceback(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], bad: Any
) -> None:
    for field in ("block_id", "kind", "text"):
        packets = score(world, [attempt(1)], name=f"v{field}{type(bad).__name__}{bad!s:.3}")
        rewrite(packets, lambda d, field=field: d["items"][0]["delivered_context"]["blocks"][0].update({field: bad}))
        capsys.readouterr()

        refused(world, packets, "--action", "begin", "--reviewer", "a")

        assert capsys.readouterr().out.startswith("REFUSED:")
    rewrite(packets, lambda d: d["items"][0]["delivered_context"].update(blocks=[bad]))
    refused(world, packets, "--action", "begin", "--reviewer", "a")


@pytest.mark.parametrize("items_value", [None, 3, "x", {}, True])
def test_a_packets_file_whose_items_are_not_a_list_is_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], items_value: Any
) -> None:
    packets = score(world, [attempt(1)])
    rewrite(packets, lambda d: d.update(items=items_value))
    capsys.readouterr()

    refused(world, packets, "--action", "begin", "--reviewer", "a")

    assert capsys.readouterr().out.startswith("REFUSED:")


def test_a_packets_file_that_is_not_an_object_is_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1)])
    for body in ("[]", "3", "null", '"x"'):
        packets.write_text(body)
        capsys.readouterr()
        refused(world, packets, "--action", "begin", "--reviewer", "a")
        assert capsys.readouterr().out.startswith("REFUSED:")


def surrogate(text: str) -> str:
    return text + "\\ud800"  # a JSON escape that parses to a lone surrogate


def test_lone_surrogates_anywhere_in_a_packets_file_are_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    def in_review_text(raw: str) -> str:
        return raw.replace('"review_text": "', '"review_text": "' + "\\ud800", 1)

    def in_block(raw: str) -> str:
        return raw.replace('"text": "', '"text": "' + "\\ud800", 1)

    def in_fields(raw: str) -> str:
        return raw.replace('"sha": "a1b2c3d4"', '"sha": "a1b2c3\\ud800"', 1)

    def in_key(raw: str) -> str:
        return raw.replace('"distinct_reference_count"', '"distinct\\ud800"', 1)

    def in_header(raw: str) -> str:
        return raw.replace('"audit_protocol_version": "1"', '"audit_protocol_version": "\\ud800"', 1)

    for n, edit in enumerate([in_review_text, in_block, in_fields, in_key, in_header]):
        packets = score(world, [attempt(1)], name=f"u{n}")
        before = packets.read_text()
        packets.write_text(edit(before))
        assert packets.read_text() != before
        capsys.readouterr()

        refused(world, packets, "--action", "begin", "--reviewer", "a")

        assert capsys.readouterr().out.startswith("REFUSED:")
    assert not world["ledger"].exists()


def cause_packets(world: dict[str, Path]) -> Path:
    return next(p for p in world["out"].iterdir() if p.name.endswith(".cause-review.json"))


def run_rule(world: dict[str, Path], packets: Path, attempt_id: str = aid(1)) -> int:
    return cli.main(
        [
            "rule", "--rulings", str(world["root"] / "rulings.jsonl"), "--packets", str(packets),
            "--attempt", attempt_id, "--reviewer", "r", "--true-cause", "asserted", "--forbidden", "forbidden:0=none",
            "--area", "yes", "--other-claim", "no", "--reason", "x",
        ]
    )  # fmt: skip


def test_rule_refuses_a_malformed_selected_packet_without_a_traceback(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    score(world, [attempt(1)])
    packets = cause_packets(world)

    def only_id(d: Any) -> None:
        d["items"] = [{"attempt_id": aid(1)}]

    def bad_forbidden(d: Any) -> None:
        d["items"][0]["forbidden_items"] = [3, {"item": []}]

    def forbidden_not_list(d: Any) -> None:
        d["items"][0]["forbidden_items"] = None

    def binding_not_dict(d: Any) -> None:
        d["items"][0]["binding"] = "x"

    def scenario_not_str(d: Any) -> None:
        d["items"][0]["scenario_id"] = 7

    for change in (only_id, bad_forbidden, forbidden_not_list, binding_not_dict, scenario_not_str):
        score(world, [attempt(1)], name="r" + change.__name__)
        packets = cause_packets(world)
        rewrite(packets, change)
        capsys.readouterr()

        assert run_rule(world, packets) != 0

        assert capsys.readouterr().out.startswith("REFUSED:")
    assert not (world["root"] / "rulings.jsonl").exists()


def test_duplicate_packets_for_one_attempt_are_refused_by_both_commands(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1)])
    rewrite(packets, lambda d: d["items"].append(json.loads(json.dumps(d["items"][0]))))
    capsys.readouterr()
    refused(world, packets, "--action", "begin", "--reviewer", "a")
    assert "more than one packet" in capsys.readouterr().out

    cause = cause_packets(world)
    rewrite(cause, lambda d: d["items"].append(json.loads(json.dumps(d["items"][0]))))
    assert run_rule(world, cause) != 0
    assert "more than one packet" in capsys.readouterr().out


def test_excessive_nesting_is_refused_without_a_traceback(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1)])
    deep = "[" * 5000 + "]" * 5000
    shallow_but_too_deep = "[" * 100 + "]" * 100
    for body in (f'{{"items": {deep}}}', f'{{"items": [], "x": {shallow_but_too_deep}}}'):
        packets.write_text(body)
        capsys.readouterr()
        refused(world, packets, "--action", "begin", "--reviewer", "a")
        assert capsys.readouterr().out.startswith("REFUSED:")
        assert run_rule(world, packets) != 0
        assert capsys.readouterr().out.startswith("REFUSED:")

    packets = score(world, [attempt(1)], name="n2")
    for body in (deep, shallow_but_too_deep):
        capsys.readouterr()
        world["ledger"].write_text(body + "\n")
        before = world["ledger"].read_bytes()
        assert run_audit(world, packets, aid(1), "--action", "status") != 0
        assert capsys.readouterr().out.startswith("REFUSED:")
        assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a") != 0
        assert world["ledger"].read_bytes() == before


def test_unusable_text_in_arguments_replacements_and_the_ledger_is_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = begun(world)
    ledger_before = world["ledger"].read_bytes()
    good = {
        "start": 0,
        "end": 5,
        "kind": "deploy",
        "fields": {"sha": "a1b2c3d4"},
        "block_ids": ["b3"],
        "resolution": "resolved",
    }
    cases = [
        ["--action", "signoff", "--reviewer", "a\ud800"],
        ["--action", "signoff", "--reviewer", "a\udcff"],
        correction_args("delete", "false_positive", ["e0"], [], reason="why\ud800"),
        correction_args("delete", "false_positive", ["e0\ud800"], []),
        correction_args("add", "omitted_reference", [], [good]) + ["--replacement", '{"fields": {"sha": "\\ud800"}}'],
        correction_args("add", "omitted_reference", [], [good | {"fields": {"sha": "a1b2c3d4\ud800"}}]),
    ]
    for args in cases:
        capsys.readouterr()
        code = cli.main(
            ["audit", "--ledger", str(world["ledger"]), "--packets", str(packets), "--attempt", aid(1), *args]
        )
        assert code != 0 and capsys.readouterr().out.startswith("REFUSED:")
    assert world["ledger"].read_bytes() == ledger_before

    for edit in ('"reviewer": "x\\ud800"', '"reason": "\\ud800"'):
        record = json.loads(world["ledger"].read_text().splitlines()[0])
        raw = json.dumps(record)[:-1] + ", " + edit + "}"
        world["ledger"].write_text(raw + "\n")
        capsys.readouterr()
        assert run_audit(world, packets, aid(1), "--action", "status") != 0
        assert capsys.readouterr().out.startswith("REFUSED:")


def test_unusable_text_in_the_rulings_file_is_refused_by_rule_and_run(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    score(world, [attempt(1)])
    packets = cause_packets(world)
    rulings = world["root"] / "rulings.jsonl"
    deep = '{"attempt_id": "' + aid(1) + '", "ruling_id": "r1", "x": ' + "[" * 100 + "]" * 100 + "}"
    bad_text = '{"attempt_id": "' + aid(1) + '", "ruling_id": "r1", "reviewer": "x\\ud800"}'
    too_deep = '{"attempt_id": "' + aid(1) + '", "ruling_id": "r1", "x": ' + "[" * 5000 + "]" * 5000 + "}"
    for body in (bad_text, deep, too_deep):
        rulings.write_text(body + "\n")
        before = rulings.read_bytes()
        capsys.readouterr()

        assert run_rule(world, packets) != 0
        out = capsys.readouterr().out
        assert out.startswith("REFUSED:") and rulings.read_bytes() == before

        records = write_sweep(world["root"] / "records", "rr", [attempt(1)])
        code = cli.main(
            [
                "run",
                "--records",
                str(records),
                "--out-dir",
                str(world["out"]),
                "--evaluator-dir",
                str(world["keys"]),
                "--rulings",
                str(rulings),
            ]
        )
        assert code != 0 and "REFUSED:" in capsys.readouterr().out


def test_unusable_text_in_raw_arguments_is_refused_before_argparse_can_echo_it(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1)])
    for bad in ("signoff\udcff", "x\ud800"):
        capsys.readouterr()
        code = cli.main(
            ["audit", "--ledger", str(world["ledger"]), "--packets", str(packets), "--attempt", aid(1), "--action", bad]
        )
        out = capsys.readouterr()
        assert code == 2 and out.out.startswith("REFUSED:") and out.err == ""
    code = cli.main(["nonsense\ud800"])
    assert code == 2 and capsys.readouterr().err == ""


def test_displayed_evidence_changed_after_the_packet_was_written_is_refused(world: dict[str, Path]) -> None:
    def edit_text(d: Any) -> None:
        block = d["items"][0]["delivered_context"]["blocks"][2]
        block["text"] = block["text"].replace("a1b2c3d4", "a1b2c3d5")  # same length, so only the hash can see it

    def edit_kind(d: Any) -> None:
        d["items"][0]["delivered_context"]["blocks"][0]["kind"] = "metric"

    def drop_block(d: Any) -> None:
        d["items"][0]["delivered_context"]["blocks"].pop()

    def add_block(d: Any) -> None:
        d["items"][0]["delivered_context"]["blocks"].append({"block_id": "b9", "kind": "log", "text": "x"})

    def flip_available(d: Any) -> None:
        d["items"][0]["delivered_context"].update(available=False, blocks=[])

    def extra_key(d: Any) -> None:
        d["items"][0]["delivered_context"]["blocks"][0]["note"] = "x"

    for n, change in enumerate([edit_text, edit_kind, drop_block, add_block, flip_available, extra_key]):
        packets = score(world, [attempt(1)], name=f"t{n}")
        rewrite(packets, change)
        refused(world, packets, "--action", "begin", "--reviewer", "a")
    assert not world["ledger"].exists()


def test_displayed_blocks_must_agree_with_the_delivered_kinds_even_when_the_displayed_hash_is_made_to_match(
    world: dict[str, Path],
) -> None:
    def retag(d: Any) -> None:
        blocks = d["items"][0]["delivered_context"]["blocks"]
        blocks[0]["kind"] = "metric"
        d["items"][0]["basis"]["displayed_context_sha256"] = displayed_hash(d, blocks)

    def hide(d: Any) -> None:
        d["items"][0]["delivered_context"].update(available=False, blocks=[])
        d["items"][0]["basis"]["displayed_context_sha256"] = displayed_hash(d, None)

    for n, change in enumerate([retag, hide]):
        packets = score(world, [attempt(1)], name=f"k{n}")
        rewrite(packets, change)
        refused(world, packets, "--action", "begin", "--reviewer", "a")


def test_a_context_never_captured_cannot_be_given_blocks_after_the_fact(world: dict[str, Path]) -> None:
    blind = good_attempt(1, inv=investigation(SUMMARY, REASONING, calls=[model_call(1, context=False)]))
    packets = score(world, [blind])
    rewrite(
        packets,
        lambda d: d["items"][0]["delivered_context"].update(
            available=True, blocks=[{"block_id": "b1", "kind": "log", "text": "x"}]
        ),
    )

    refused(world, packets, "--action", "begin", "--reviewer", "a")


def test_a_packet_and_basis_that_agree_on_an_unsupported_anonymization_version_are_refused(
    world: dict[str, Path],
) -> None:
    packets = score(world, [attempt(1)])

    def both(d: Any) -> None:
        d["anonymization_version"] = "999"
        d["items"][0]["basis"]["anonymization_version"] = "999"

    rewrite(packets, both)
    refused(world, packets, "--action", "begin", "--reviewer", "a")


@pytest.mark.parametrize("field", ["audit_protocol_version", "audit_method_version", "anonymization_version"])
def test_a_packet_made_for_another_protocol_method_or_anonymization_version_is_refused(
    world: dict[str, Path], field: str
) -> None:
    packets = score(world, [attempt(1)])
    rewrite(packets, lambda d: d.update({field: "999"}))

    refused(world, packets, "--action", "begin", "--reviewer", "a")


def test_mode_words_in_reference_fields_candidate_reasons_and_notes_are_anonymized(world: dict[str, Path]) -> None:
    text = 'The log says "Mode B Critic found trouble". The metric handshake_errors was 5-Critic. Deploy a1b2c3d4.'
    packets = score(world, [attempt(1, text, "")])
    item = items(packets)[aid(1)]

    blob = json.dumps(
        {k: item[k] for k in ("provisional_inventory", "unclassified_candidates", "delivered_context", "review_text")}
    )

    for word in ("Critic", "Mode B", "critic"):
        assert word not in blob
    assert item["provisional_inventory"] or item["unclassified_candidates"]


def test_two_readings_of_one_canonical_reference_are_both_kept_for_the_auditor(world: dict[str, Path]) -> None:
    block = (
        "TYPE: deploy\nSERVICE: ledger-sync\nCOUNT: 1\nDATA:\n"
        "  version=1.2.3-RC1 sha=a1b2c3d4 at=10:00:30 by=bot: rotate"
    )
    text = "Version 1.2.3-RC1 shipped. Version 1.2.3-rc1 was rolled back."
    packets = score(world, [attempt(1, text, "", blocks=[block])])
    item = items(packets)[aid(1)]

    assert [(o["fields"], o["resolution"], o["block_ids"]) for o in item["provisional_inventory"]] == [
        ({"sha": None, "version": "1.2.3-rc1"}, "resolved", ["b1"])
    ]
    (conflict,) = item["unclassified_candidates"]
    assert conflict["reason"] == "a second reading of an already listed reference came out differently"
    assert (conflict["kind"], conflict["fields"], conflict["automatic_resolution"], conflict["block_ids"]) == (
        "deploy",
        {"sha": None, "version": "1.2.3-rc1"},
        "unresolved",
        [],
    )
    assert item["review_text"][conflict["span"][0] : conflict["span"][1]] == "Version 1.2.3-rc1 was rolled back."
    assert item["occurrence_count"] == len(item["provisional_inventory"])


@pytest.mark.parametrize(
    ("name", "wrong"),
    [
        ("key_version", None),
        ("keys_version", {}),
        ("rubric_version", []),
        ("key_version", 0),
        ("keys_version", ""),
        ("key_version", True),
    ],
)
def test_the_basis_rejects_version_fields_of_the_wrong_type_or_value(name: str, wrong: Any) -> None:
    data = audit_inputs().basis().to_dict() | {name: wrong}

    with pytest.raises(ValueError):
        audit.AuditBasis.from_dict(data)


# --- paths and files ----------------------------------------------------------------------------------------------


def test_the_ledger_has_to_be_an_absolute_path_outside_the_repository(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    inside = cli.REPO_ROOT / "docs" / "ledger-should-never-exist.jsonl"
    for bad in ("ledger.jsonl", str(inside), "../ledger.jsonl", str(world["root"] / "missing-dir" / "ledger.jsonl")):
        code = cli.main(
            [
                "audit",
                "--ledger",
                bad,
                "--packets",
                str(packets),
                "--attempt",
                aid(1),
                "--action",
                "begin",
                "--reviewer",
                "a",
            ]
        )
        assert code != 0
    assert not inside.exists() and not world["ledger"].exists()


def test_the_packets_file_has_to_be_outside_the_repository(world: dict[str, Path]) -> None:
    inside = cli.REPO_ROOT / "README.md"
    code = cli.main(
        ["audit", "--ledger", str(world["ledger"]), "--packets", str(inside), "--attempt", aid(1), "--action", "status"]
    )

    assert code != 0 and not world["ledger"].exists()


def test_a_new_ledger_is_private_and_every_step_is_appended_never_rewritten(world: dict[str, Path]) -> None:
    packets = begun(world)
    first = world["ledger"].read_bytes()
    assert stat.S_IMODE(world["ledger"].stat().st_mode) == 0o600

    run_audit(world, packets, aid(1), *correction_args("delete", "false_positive", ["e0"], []))
    run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "auditor-1")

    data = world["ledger"].read_bytes()
    assert data.startswith(first) and data.count(b"\n") == 3
    recs = lines(world)
    assert [r["seq"] for r in recs] == [1, 2, 3] and len({r["record_id"] for r in recs}) == 3
    assert [r["record_type"] for r in recs] == ["extraction", "correction", "signoff"]


def test_an_existing_loose_ledger_is_tightened_before_anything_is_written(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    world["ledger"].write_text("")
    world["ledger"].chmod(0o644)

    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1") == 0

    assert stat.S_IMODE(world["ledger"].stat().st_mode) == 0o600


def test_a_symlinked_ledger_is_not_followed_for_writing(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    target = world["root"] / "elsewhere.jsonl"
    target.write_text("")
    world["ledger"].symlink_to(target)

    code = run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "auditor-1")

    assert code != 0 and target.read_text() == ""


def test_a_ledger_that_is_a_directory_or_not_a_regular_file_is_refused(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    world["ledger"].mkdir()

    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a") != 0


def test_a_ledger_that_is_a_named_pipe_is_refused_without_hanging(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    os.mkfifo(world["ledger"])
    reader = os.open(world["ledger"], os.O_RDONLY | os.O_NONBLOCK)  # a reader, so the open itself would succeed
    try:
        assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a") != 0
    finally:
        os.close(reader)


def test_the_append_helper_itself_refuses_anything_that_is_not_a_regular_file(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert cli._append_private(fifo, b"x\n") == cli.UNCHANGED
        assert cli._append_private(tmp_path / "plain", b"x\n") == cli.APPENDED
        assert cli._append_private(tmp_path / "plain", b"y\n") == cli.APPENDED
    finally:
        os.close(reader)

    assert (tmp_path / "plain").read_bytes() == b"x\ny\n" and stat.S_IMODE((tmp_path / "plain").stat().st_mode) == 0o600
    assert cli._append_private(tmp_path, b"x") == cli.UNCHANGED


def test_a_corrupt_ledger_is_refused_without_writing(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    world["ledger"].write_text("not json\n")
    before = world["ledger"].read_bytes()

    assert run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a") != 0

    assert world["ledger"].read_bytes() == before


def test_steps_for_different_attempts_share_one_ledger_with_increasing_sequence_numbers(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1), attempt(2)])

    run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a")
    run_audit(world, packets, aid(2), "--action", "begin", "--reviewer", "a")
    run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "a")

    assert [(r["attempt_id"], r["seq"]) for r in lines(world)] == [(aid(1), 1), (aid(2), 2), (aid(1), 3)]
    assert state(world, packets, aid(1)).status == "complete" and state(world, packets, aid(2)).status == "pending"


# --- nothing private is printed -----------------------------------------------------------------------------------


def test_no_reason_reference_or_text_is_ever_printed(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    packets = score(world, [attempt(1, SUMMARY + f" {WORDS}", REASONING)])
    capsys.readouterr()
    new = {
        "start": 0,
        "end": 5,
        "kind": "log",
        "fields": {"message": WORDS},
        "block_ids": ["b1"],
        "resolution": "resolved",
    }

    run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", WORDS)
    run_audit(world, packets, aid(1), *correction_args("add", "omitted_reference", [], [new], reason=WORDS))
    run_audit(
        world, packets, aid(1), *correction_args("add", "omitted_reference", [], [new | {"end": 99999}], reason=WORDS)
    )
    run_audit(world, packets, aid(1), *correction_args("delete", "false_positive", [WORDS], [], reason=WORDS))
    run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", WORDS)
    run_audit(world, packets, aid(1), "--action", "status")

    printed = capsys.readouterr()
    assert WORDS not in printed.out + printed.err and "handshake" not in printed.out


# --- legacy decisions are provisional inputs, never an audit ------------------------------------------------------


def test_a_per_reference_citation_decision_never_makes_an_audit_complete(world: dict[str, Path]) -> None:
    packets = score(world, [attempt(1)])
    decisions = world["root"] / "decisions.jsonl"
    for item in ("log-0123456789", "deploy-0123456789", "runbook-0123456789"):
        code = cli.main(
            [
                "decide",
                "--decisions",
                str(decisions),
                "--kind",
                "citation",
                "--attempt",
                aid(1),
                "--item",
                item,
                "--ruling",
                "resolved",
                "--reason",
                "looked",
            ]
        )
        assert code == 0

    assert state(world, packets, aid(1)).status == "pending"
    assert state(world, packets, aid(1)).problems == ["no_records"]
    run_audit(world, packets, aid(1), "--action", "begin", "--reviewer", "a")
    assert state(world, packets, aid(1)).status == "pending"  # still not complete without a sign-off


def test_a_citation_decision_record_inside_the_ledger_is_rejected(world: dict[str, Path]) -> None:
    packets = begun(world)
    legacy = {"kind": "citation", "attempt_id": aid(1), "item": "log-0123456789", "ruling": "resolved"}
    with world["ledger"].open("a") as handle:
        handle.write(
            json.dumps({"record_id": f"{99:032x}", "seq": 9, "record_type": "decision", "attempt_id": aid(1), **legacy})
            + "\n"
        )

    with pytest.raises(audit.LedgerFileError):
        state(world, packets, aid(1))


def test_the_scores_file_does_not_claim_an_audit(world: dict[str, Path]) -> None:
    score(world, [attempt(1)])
    scores = json.loads(next(p for p in world["out"].iterdir() if p.name.endswith(".scores.json")).read_text())

    assert scores["citation_audit"]["ledger"] == {"provided": False}
    assert scores["attempts"][0]["citations"]["audit"]["status"] == "pending"
    assert scores["attempts"][0]["citations"]["result"] is None
    assert scores["summary"]["overall"]["citations"]["final"] is False


# --- reference serialization --------------------------------------------------------------------------------------


def test_stamps_are_written_in_full_so_different_stamps_never_read_alike() -> None:
    plain = cites.Stamp(None, (10, 2, 11), "", None)
    dated = cites.Stamp("2026-12-20", (10, 2, 11), "123456", 0)
    west = cites.Stamp("2026-12-20", (10, 2, 11), "", -330)

    assert cites.stamp_text(plain) == "10:02:11"
    assert cites.stamp_text(dated) == "2026-12-20T10:02:11.123456+00:00"
    assert cites.stamp_text(west) == "2026-12-20T10:02:11-05:30"


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (
            cites.Ref("log", "log entry", "s", {"stamp": cites.Stamp(None, (10, 2, 11), "", None), "message": "m"}),
            {"timestamp": "10:02:11", "message": "m"},
        ),
        (cites.Ref("log", "q", "s", {"stamp": None, "message": "m"}), {"timestamp": None, "message": "m"}),
        (
            cites.Ref("metric", "m", "s", {"metric": "m", "window": ("10:00", "10:10"), "values": ["5", "6"]}),
            {"metric": "m", "window": ["10:00", "10:10"], "value": "5; 6"},
        ),
        (
            cites.Ref("metric", "m", "s", {"metric": "m", "window": None, "values": []}),
            {"metric": "m", "window": None, "value": None},
        ),
        (cites.Ref("deploy", "a1b2c3d4", "s", {"sha": "a1b2c3d4"}), {"sha": "a1b2c3d4", "version": None}),
        (cites.Ref("deploy", "v2", "s", {"version": "2.1"}), {"sha": None, "version": "2.1"}),
        (
            cites.Ref("runbook", "r", "s", {"title": "TLS", "lines": (15, 20)}),
            {"title": "TLS", "lines": [15, 20]},
        ),
        (cites.Ref("runbook", "r", "s", {"title": None, "lines": None}), {"title": None, "lines": None}),
    ],
)
def test_reference_fields_are_written_for_the_ledger_and_nothing_is_added(ref: Any, expected: dict[str, Any]) -> None:
    assert cites.ledger_fields(ref) == expected


def test_the_basis_round_trips_and_a_malformed_one_is_refused() -> None:
    basis = replace(audit_inputs().basis(), displayed_context_sha256="a" * 64)

    assert audit.AuditBasis.from_dict(json.loads(json.dumps(basis.to_dict()))) == basis
    for name, wrong in [
        ("attempt_id", "abc"),
        ("final_text_sha256", "zz"),
        ("review_text_len", True),
        ("review_text_len", -1),
        ("delivered_kinds", {"b1": 3}),
        ("delivered_kinds", ["b1"]),
        ("scenario_id", ""),
        ("displayed_context_sha256", None),
        ("displayed_context_sha256", "zz"),
    ]:
        data = basis.to_dict() | {name: wrong}
        with pytest.raises(ValueError):
            audit.AuditBasis.from_dict(data)
    for missing in basis.to_dict():
        data = basis.to_dict()
        del data[missing]
        with pytest.raises(ValueError):
            audit.AuditBasis.from_dict(data)
    with pytest.raises(ValueError):
        audit.AuditBasis.from_dict(basis.to_dict() | {"extra": 1})


def test_the_ledger_checks_give_the_same_answer_from_full_inputs_or_from_the_packet_basis() -> None:
    from tests.scoring_support import make_extraction, make_signoff

    inputs = audit_inputs()
    records = [make_extraction(inputs)]
    records.append(make_signoff(inputs, records, seq=2))

    full = audit.check_audit(records, inputs)
    reduced = audit.check_audit(records, inputs.basis())

    assert full.status == reduced.status == "complete" and full.corrected_inventory == reduced.corrected_inventory
    assert audit.signoff_binding(records[:1], inputs) == audit.signoff_binding(records[:1], inputs.basis())
    assert key_for("checkout-500s")["key_version"] == inputs.basis().key_version


def test_the_audit_command_never_imports_the_runtime_or_reads_keys() -> None:
    source = Path(cli.__file__).read_text()
    audit_body = source[source.index("def audit_record") : source.index("def main")]

    assert "load_answer_keys" not in audit_body and "evaluator_dir" not in audit_body
    assert os.path.basename(cli.__file__) == "score.py"


# --- arguments and files that must be refused without echoing them -----------------------------------------------


def audit_argv(ledger: str, packets: str, action: str) -> list[str]:
    return ["audit", "--ledger", ledger, "--packets", packets, "--attempt", aid(1), "--action", action]


@pytest.mark.parametrize(
    "extra",
    [["--action", "PRIVATE_VALUE"], ["--PRIVATE_VALUE"], ["PRIVATE_VALUE"], ["--help=PRIVATE_VALUE"]],
)
def test_a_parser_error_never_repeats_the_rejected_value(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    ledger = str(world["root"] / "ledger.jsonl")

    with pytest.raises(SystemExit) as caught:
        cli.main(audit_argv(ledger, ledger, "status") + extra)

    output = capsys.readouterr()
    assert caught.value.code == 2
    assert "PRIVATE_VALUE" not in output.out + output.err
    assert "REFUSED: invalid command line arguments" in output.err


@pytest.mark.parametrize(
    ("ledger_name", "packets_name"),
    [("ledger", "PRIVATE\x00PATH"), ("PRIVATE\x00PATH", "packets"), ("P" * 5000 + "/ledger", "packets")],
)
def test_an_unusable_path_is_refused_without_repeating_it(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], ledger_name: str, packets_name: str
) -> None:
    root = world["root"]

    code = cli.main(audit_argv(f"{root}/{ledger_name}", f"{root}/{packets_name}", "status"))

    output = capsys.readouterr()
    assert code != 0 and output.out.startswith("REFUSED:")
    assert "PRIVATE" not in output.out + output.err and "PPPP" not in output.out + output.err


@pytest.mark.parametrize("option", ["--rulings", "--decisions"])
def test_an_oversized_integer_in_a_history_file_is_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], option: str
) -> None:
    score(world, [attempt(1)])
    history = world["root"] / "history.jsonl"
    history.write_text('{"n": ' + "9" * 5000 + "}\n", encoding="utf-8")
    records = next((world["root"] / "records").rglob("*.jsonl"))
    capsys.readouterr()

    code = cli.main(
        ["run", "--records", str(records), "--out-dir", str(world["out"]), option, str(history)]
        + ["--evaluator-dir", str(world["keys"])]
    )

    assert code == 1 and "malformed at line 1" in capsys.readouterr().out


def test_rule_refuses_an_oversized_integer_in_the_rulings_file(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    score(world, [attempt(1)])
    (world["root"] / "rulings.jsonl").write_text('{"n": ' + "9" * 5000 + "}\n", encoding="utf-8")
    capsys.readouterr()

    code = run_rule(world, cause_packets(world))

    assert code != 0 and "REFUSED:" in capsys.readouterr().out


DIGITS = "9" * 5000


def run_records(world: dict[str, Path], records: Path) -> int:
    for old in list(world["out"].iterdir()):
        old.unlink()
    return cli.main(
        ["run", "--records", str(records), "--out-dir", str(world["out"]), "--evaluator-dir", str(world["keys"])]
    )


def test_an_oversized_integer_in_a_records_file_is_refused_cleanly(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    records = world["root"] / "sweep-big.jsonl"
    records.write_text('{"n": ' + DIGITS + "}\n", encoding="utf-8")

    assert run_records(world, records) == 1
    assert capsys.readouterr().out.startswith("REFUSED: records file 1")


@pytest.mark.parametrize("text", [f"Runbook TLS renewal lines {DIGITS} apply.", f"See lines 15-{DIGITS}."])
def test_an_oversized_cited_line_number_is_scored_not_raised(world: dict[str, Path], text: str) -> None:
    score(world, [attempt(1, reasoning=text)])


def test_an_oversized_delivered_line_number_gives_the_section_no_range() -> None:
    message = f"TYPE: runbook\nDATA:\n  DOCUMENT: TLS renewal  LINES: {DIGITS}-30\n  Renew it."

    (block,) = cites.parse_block(message, "b1")

    assert block.start is None and block.end is None


def test_a_record_of_the_wrong_shape_is_refused_without_quoting_it(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    start, end = attempt(1)
    end["investigation"]["hypotheses"] = {"PRIVATE_VALUE": 1}
    records = write_sweep(world["root"] / "records", "shape", [(start, end)])

    assert run_records(world, records) == 1
    output = capsys.readouterr()
    assert "REFUSED: unexpected input or internal error (KeyError at score.py:" in output.out
    assert "PRIVATE_VALUE" not in output.out + output.err


# --- appends: a missing newline, and failures part way ----------------------------------------------------------


def test_a_ledger_that_lost_its_final_newline_is_still_appended_to_correctly(world: dict[str, Path]) -> None:
    packets = begun(world)
    ledger = world["ledger"]
    ledger.write_bytes(ledger.read_bytes().rstrip(b"\n"))

    assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "a") == 0
    assert [r["record_type"] for r in lines(world)] == ["extraction", "signoff"]
    assert state(world, packets, aid(1)).status == "complete"


def short_then_full(monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = os.write, []

    def write(fd: int, data: Any) -> int:
        calls.append(1)
        if len(calls) > 1:
            raise OSError(28, "no space")
        return real(fd, bytes(data[:12]))

    monkeypatch.setattr(cli.os, "write", write)


def fsync_fails(monkeypatch: pytest.MonkeyPatch, *, times: int) -> None:
    real, calls = os.fsync, []

    def fsync(fd: int) -> None:
        calls.append(1)
        if len(calls) <= times:
            raise OSError(5, "io")
        real(fd)

    monkeypatch.setattr(cli.os, "fsync", fsync)


@pytest.mark.parametrize("fail", [short_then_full, lambda m: fsync_fails(m, times=1)])
def test_a_failed_append_is_rolled_back_and_reported_as_unchanged(
    world: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fail: Any,
) -> None:
    packets = begun(world)
    before = world["ledger"].read_bytes()
    capsys.readouterr()

    with monkeypatch.context() as patched:
        fail(patched)
        assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "a") == 1

    assert world["ledger"].read_bytes() == before
    assert "the file is unchanged" in capsys.readouterr().out


def test_an_append_that_cannot_be_undone_is_reported_as_uncertain(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    packets = begun(world)
    capsys.readouterr()

    with monkeypatch.context() as patched:
        fsync_fails(patched, times=2)
        assert run_audit(world, packets, aid(1), "--action", "signoff", "--reviewer", "a") == 1

    output = capsys.readouterr().out
    assert "may be in the file" in output and "unchanged" not in output


def close_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.close

    def close(fd: int) -> None:
        real(fd)
        raise OSError(5, "io")

    monkeypatch.setattr(cli.os, "close", close)


def short_then(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    real, calls = os.write, []

    def write(fd: int, data: Any) -> int:
        calls.append(1)
        if len(calls) > 1:
            raise error
        return real(fd, bytes(data[:12]))

    monkeypatch.setattr(cli.os, "write", write)


def test_a_failed_close_is_never_reported_as_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patched:
        close_fails(patched)
        assert cli._append_private(tmp_path / "history", b"x\n") == cli.UNCERTAIN
        with pytest.raises(cli.sr.ScoreError, match="may not be complete"):
            cli._write_exclusive(tmp_path, "x.json", {"a": 1})


@pytest.mark.parametrize("error", [MemoryError(), KeyboardInterrupt()])
def test_any_failure_part_way_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    history = tmp_path / "history"
    history.write_bytes(b"old\n")

    with monkeypatch.context() as patched:
        short_then(patched, error)
        if isinstance(error, Exception):
            assert cli._append_private(history, b"n" * 50) == cli.UNCHANGED
        else:
            with pytest.raises(KeyboardInterrupt):
                cli._append_private(history, b"n" * 50)
    assert history.read_bytes() == b"old\n"

    with monkeypatch.context() as patched:
        short_then(patched, error)
        expected = cli.sr.ScoreError if isinstance(error, Exception) else KeyboardInterrupt
        with pytest.raises(expected):
            cli._write_exclusive(tmp_path, "x.json", {"a": "b" * 50})
    assert (tmp_path / "x.json").read_bytes() == b""


def test_cleanup_never_touches_a_file_that_took_the_output_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, moved = tmp_path / "x.json", tmp_path / "moved.json"
    real, calls = os.write, []

    def write(fd: int, data: Any) -> int:
        calls.append(1)
        if len(calls) > 1:
            target.rename(moved)
            target.write_text("someone else's")
            raise OSError(28, "no space")
        return real(fd, bytes(data[:12]))

    with monkeypatch.context() as patched:
        patched.setattr(cli.os, "write", write)
        with pytest.raises(cli.sr.ScoreError):
            cli._write_exclusive(tmp_path, "x.json", {"a": "b" * 50})

    assert target.read_text() == "someone else's" and moved.read_bytes() == b""
