"""Citation results of record come only from complete, current ledger audits (TASKS.md item 14). Every input here is
synthetic. Audits are recorded through the real `audit` command and read back by the real `run` command."""

import json
from pathlib import Path
from typing import Any

import pytest
from evaluator import score as cli
from evaluator import score_records as sr

from tests.scoring_support import (
    ALL_BLOCKS,
    aid,
    finished,
    good_attempt,
    investigation,
    model_call,
    started,
    write_keys,
    write_sweep,
)

FIGURES = (*sr.CITATION_COUNTS, "results", "integrity", "resolved_share")


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    return {"root": tmp_path, "keys": write_keys(tmp_path / "keys"), "ledger": tmp_path / "ledger.jsonl"}


def attempt(n: int, reasoning: str, scenario: str = "checkout-500s", **kwargs: Any) -> Any:
    return good_attempt(n, scenario, inv=investigation("The certificate expired.", reasoning, **kwargs))


GOOD = "The log at 10:02:11 shows the handshake failure."
TWICE = GOOD + " The log at 10:02:11 confirms it again."


def run(world: dict[str, Path], records: Path, *, ledger: bool = True) -> tuple[dict[str, Any], Path]:
    out = world["root"] / f"out{len(list(world['root'].glob('out*')))}"
    out.mkdir()
    args = ["run", "--records", str(records), "--out-dir", str(out), "--evaluator-dir", str(world["keys"])]
    if ledger and world["ledger"].exists():
        args += ["--audit-ledger", str(world["ledger"])]
    assert cli.main(args) == 0
    return json.loads(next(out.glob("*.scores.json")).read_text()), next(out.glob("*.citation-audit.json"))


def audit_step(world: dict[str, Path], packets: Path, n: int, action: str, *extra: str) -> None:
    args = ["audit", "--ledger", str(world["ledger"]), "--packets", str(packets), "--attempt", aid(n)]
    assert cli.main([*args, "--action", action, "--reviewer", "auditor-1", *extra]) == 0


def sign(world: dict[str, Path], packets: Path, *numbers: int) -> None:
    for n in numbers:
        audit_step(world, packets, n, "begin")
        audit_step(world, packets, n, "signoff")


def records_for(world: dict[str, Path], *attempts: Any, name: str = "s1") -> Path:
    return write_sweep(world["root"] / "records", name, list(attempts))


def citations(scores: dict[str, Any], n: int = 1) -> dict[str, Any]:
    return next(a for a in scores["attempts"] if a["attempt_id"] == aid(n))["citations"]


def assert_withheld(summary: dict[str, Any]) -> None:
    assert summary["final"] is False and all(summary[name] is None for name in FIGURES)


def test_a_signed_audit_gives_the_result_of_record_and_groups_repeats(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, TWICE))
    before, packets = run(world, records)
    assert citations(before)["result"] is None and before["summary"]["overall"]["citations"]["final"] is False
    sign(world, packets, 1)

    scores, _ = run(world, records)

    one = citations(scores)
    assert (one["result"], one["refs_total"], one["refs_resolved"], one["refs_weak"]) == ("pass", 1, 1, 1)
    assert len(one["references"][0]["occurrences"]) == 2
    assert one["audit"]["status"] == "complete" and one["audit"]["ledger_revision"] == 0
    assert one["audit"]["binding"]["corrected_inventory_sha256"] == one["audit"]["corrected_inventory_sha256"]
    assert scores["citation_audit"]["ledger"]["sha256"] == sr.digest(world["ledger"].read_bytes())
    summary = scores["summary"]["overall"]["citations"]
    assert summary["final"] is True and summary["results"] == {"pass": 1, "fail": 0, "none": 0}
    assert summary["integrity"] == {"pass_runs": 1, "runs_with_a_hypothesis": 1, "value": 1.0}
    assert scores["scorer_version"] == sr.SCORER_VERSION


def test_a_correction_replaces_the_automatic_reading_and_needs_a_new_signoff(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, GOOD))
    _, packets = run(world, records)
    sign(world, packets, 1)
    correction = ["--ruling", "false_positive", "--target", "e0", "--reason", "not a reference"]
    audit_step(world, packets, 1, "delete", *correction)

    stale, _ = run(world, records)
    assert citations(stale)["audit"]["status"] == "rejected_stale" and citations(stale)["result"] is None
    assert_withheld(stale["summary"]["overall"]["citations"])

    audit_step(world, packets, 1, "signoff")
    fixed, _ = run(world, records)

    one = citations(fixed)
    # An audited empty inventory is `none`, never a pass, whatever the extractor read.
    assert (one["result"], one["refs_total"]) == ("none", 0)
    assert one["provisional"]["refs_total"] == 1
    assert fixed["summary"]["overall"]["citations"]["integrity"]["value"] == 0.0
    assert fixed["summary"]["overall"]["citations"]["resolved_share"] is None


def test_an_ambiguous_reference_the_auditor_leaves_open_counts_unresolved(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, GOOD))
    _, packets = run(world, records)
    audit_step(world, packets, 1, "begin")
    item = json.loads(packets.read_text())["items"][0]
    found = {k: v for k, v in item["provisional_inventory"][0].items() if k not in ("occ_id", "automatic")}
    change = {**found, "resolution": "unresolved_ambiguous"}
    audit_step(
        world, packets, 1, "change", "--ruling", "wrong_resolution", "--target", "e0",
        "--replacement", json.dumps(change), "--reason", "cannot tell",
    )  # fmt: skip
    audit_step(world, packets, 1, "signoff")

    one = citations(run(world, records)[0])

    assert (one["result"], one["refs_unresolved"], one["refs_unresolved_ambiguous"]) == ("fail", 1, 1)


def test_one_unaudited_run_withholds_every_aggregate_but_keeps_complete_runs(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, GOOD), attempt(2, GOOD, "payments-timeout"))
    _, packets = run(world, records)
    sign(world, packets, 1)

    scores, _ = run(world, records)

    assert citations(scores, 1)["result"] == "pass" and citations(scores, 2)["result"] is None
    summary = scores["summary"]
    assert_withheld(summary["overall"]["citations"])
    for group in summary["by_scenario"].values():
        assert_withheld(group["citations"])
    assert summary["by_scenario"]["checkout-500s"]["citations"]["coverage"]["complete"] == 1
    coverage = summary["overall"]["citations"]["coverage"]
    assert (coverage["required"], coverage["complete"], coverage["pending"]) == (2, 1, 1)


def test_a_failed_run_is_audited_and_counted_and_a_run_with_no_text_is_not_applicable(world: dict[str, Path]) -> None:
    failed = (
        started(aid(2), "checkout-500s", 2),
        finished(aid(2), "checkout-500s", 2, status="investigation_failed", inv=investigation("Expired.", GOOD)),
    )
    silent = (started(aid(3), "checkout-500s", 3), finished(aid(3), "checkout-500s", 3, status="crashed"))
    records = records_for(world, attempt(1, GOOD), failed, silent)
    _, packets = run(world, records)
    sign(world, packets, 1, 2)

    scores, _ = run(world, records)

    assert citations(scores, 3)["result"] == "not-applicable"
    summary = scores["summary"]["overall"]["citations"]
    assert summary["coverage"]["required"] == 2 and summary["coverage"]["not_applicable"] == 1
    assert summary["denominators"] == {"runs": 3, "runs_with_a_hypothesis": 2}
    assert summary["final"] is True and summary["refs_total"] == 2


def test_context_that_was_never_captured_blocks_the_figures_even_when_signed(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, GOOD, calls=[model_call(1, context=False)]))
    _, packets = run(world, records)
    sign(world, packets, 1)

    scores, _ = run(world, records)

    one = citations(scores)
    assert one["audit"]["status"] == "unavailable_context" and one["audit"]["ledger_status"] == "complete"
    assert one["result"] is None and one["refs_total"] is None
    assert_withheld(scores["summary"]["overall"]["citations"])
    assert "citation_context_unavailable" in scores["attempts"][0]["flags"]


@pytest.mark.parametrize("change", ["text", "delivered", "key"])
def test_an_audit_of_other_inputs_is_stale(world: dict[str, Path], change: str) -> None:
    records = records_for(world, attempt(1, GOOD))
    _, packets = run(world, records)
    sign(world, packets, 1)
    if change == "text":
        records = records_for(world, attempt(1, GOOD + " Indeed."), name="s2")
    elif change == "delivered":
        records = records_for(world, attempt(1, GOOD, blocks=ALL_BLOCKS[:1]), name="s2")
    else:
        keys = next(world["keys"].glob("*.json"))
        keys.write_text(keys.read_text().replace('"area_terms": ["ledger-sync"', '"area_terms": ["other"'))

    one = citations(run(world, records)[0])

    assert one["audit"]["status"] == "rejected_stale" and one["result"] is None


def test_a_latest_invalid_signoff_does_not_fall_back_to_an_earlier_one(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, GOOD))
    _, packets = run(world, records)
    sign(world, packets, 1)
    last = json.loads(world["ledger"].read_text().splitlines()[-1])
    broken = {**last, "record_id": "f" * 32, "seq": last["seq"] + 1, "audit_complete": False}
    with world["ledger"].open("a") as ledger:
        ledger.write(json.dumps(broken) + "\n")

    one = citations(run(world, records)[0])

    assert one["audit"]["status"] == "rejected_incomplete" and one["result"] is None


def test_legacy_decisions_and_packets_stay_provisional(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    records = records_for(world, attempt(1, "See deploy ffff000."))

    scores, packets = run(world, records)

    one = citations(scores)
    assert one["provisional"]["result"] == "fail" and one["result"] is None
    assert "citation_failure" not in scores["attempts"][0]["flags"]
    assert "citation_results" not in scores["summary"]["overall"]
    review = json.loads(next(packets.parent.glob("*.citation-review.json")).read_text())
    assert review["status"].startswith("provisional")
    assert "citation audit: 0 of 1 complete; aggregate citation figures withheld" in capsys.readouterr().out


@pytest.mark.parametrize("content", ["not json\n", '{"record_id": 1}\n'])
def test_an_untrustworthy_ledger_refuses_the_run_and_writes_nothing(world: dict[str, Path], content: str) -> None:
    records = records_for(world, attempt(1, GOOD))
    world["ledger"].write_text(content)
    out = world["root"] / "refused"
    out.mkdir()

    code = cli.main(
        ["run", "--records", str(records), "--out-dir", str(out), "--evaluator-dir", str(world["keys"])]
        + ["--audit-ledger", str(world["ledger"])]
    )

    assert code == 1 and list(out.iterdir()) == []


@pytest.mark.parametrize("path", ["relative.jsonl", "/nowhere/ledger.jsonl", __file__])
def test_the_ledger_must_be_an_existing_file_outside_the_repository(world: dict[str, Path], path: str) -> None:
    records = records_for(world, attempt(1, GOOD))
    out = world["root"] / "refused"
    out.mkdir()

    code = cli.main(
        ["run", "--records", str(records), "--out-dir", str(out), "--evaluator-dir", str(world["keys"])]
        + ["--audit-ledger", path]
    )

    assert code == 1 and list(out.iterdir()) == []


def test_a_per_reference_decision_never_completes_an_audit(world: dict[str, Path]) -> None:
    records = records_for(world, attempt(1, "See deploy ffff000."))
    ref_id = citations(run(world, records)[0])["provisional"]["refs"][0]["ref_id"]
    decisions = world["root"] / "decisions.jsonl"
    args = ["decide", "--decisions", str(decisions), "--kind", "citation", "--attempt", aid(1)]
    assert cli.main([*args, "--item", ref_id, "--ruling", "resolved", "--reason", "r"]) == 0
    out = world["root"] / "decided"
    out.mkdir()

    args = ["run", "--records", str(records), "--out-dir", str(out), "--evaluator-dir", str(world["keys"])]
    assert cli.main([*args, "--decisions", str(decisions)]) == 0

    one = citations(json.loads(next(out.glob("*.scores.json")).read_text()))
    assert one["result"] is None and one["refs_total"] is None


def test_evidence_only_another_run_was_given_stays_unresolved(world: dict[str, Path]) -> None:
    records = records_for(
        world, attempt(1, "See deploy a1b2c3d4.", blocks=ALL_BLOCKS[:1]), attempt(2, "See deploy a1b2c3d4.")
    )
    _, packets = run(world, records)
    sign(world, packets, 1, 2)

    scores, _ = run(world, records)

    assert citations(scores, 1)["result"] == "fail" and citations(scores, 2)["result"] == "pass"
    summary = scores["summary"]["overall"]["citations"]
    assert summary["integrity"]["value"] == 0.5 and summary["resolved_share"] == 0.5
    assert "citation_failure" in scores["attempts"][0]["flags"]


def test_the_published_hash_is_of_the_bytes_that_were_scored(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    records = records_for(world, attempt(1, GOOD))
    _, packets = run(world, records)
    audit_step(world, packets, 1, "begin")
    unsigned = world["ledger"].read_bytes()
    audit_step(world, packets, 1, "signoff")
    signed = world["ledger"].read_bytes()
    world["ledger"].write_bytes(unsigned)
    real = Path.read_bytes

    def swap_after_reading(path: Path) -> bytes:
        data = real(path)
        if path.name == world["ledger"].name:
            path.write_bytes(signed if data == unsigned else unsigned)
        return data

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", swap_after_reading)
        scores, _ = run(world, records)

    assert scores["citation_audit"]["ledger"]["sha256"] == sr.digest(unsigned)
    assert citations(scores)["audit"]["status"] == "pending" and citations(scores)["result"] is None


def inventory(world: dict[str, Path], reasoning: str) -> tuple[dict[str, Any], Path, Path]:
    records = records_for(world, attempt(1, reasoning))
    _, packets = run(world, records)
    return json.loads(packets.read_text())["items"][0], packets, records


def listed(item: dict[str, Any]) -> list[str]:
    return [item["review_text"][o["start"] : o["end"]] for o in item["provisional_inventory"]]


@pytest.mark.parametrize(
    ("reasoning", "places"),
    [
        (TWICE, [GOOD, "The log at 10:02:11 confirms it again."]),
        (GOOD + " " + GOOD, [GOOD, GOOD]),
        ("The log at 10:02:11 failed, and again the log at 10:02:11 shows it.", ["10:02:11", "10:02:11"]),
        ("Deploy a1b2c3d4 rotated it; deploy a1b2c3d4 is the change.", ["a1b2c3d4", "a1b2c3d4"]),
        ("Metric handshake_errors rose to 5 and handshake_errors stayed high.", ["handshake_errors"] * 2),
    ],
)
def test_every_repeated_occurrence_is_listed_with_its_own_span(
    world: dict[str, Path], reasoning: str, places: list[str]
) -> None:
    item, packets, records = inventory(world, reasoning)

    assert listed(item) == places
    assert len({(o["start"], o["end"]) for o in item["provisional_inventory"]}) == len(places)
    assert (item["occurrence_count"], item["distinct_reference_count"]) == (len(places), 1)
    sign(world, packets, 1)
    one = citations(run(world, records)[0])
    assert one["refs_total"] == 1 and len(one["references"][0]["occurrences"]) == len(places)


@pytest.mark.parametrize(
    "reasoning",
    [
        'At 10:02:11 the log showed "handshake failed"; at 10:02:11 it also showed "certificate has expired".',
        "The runbook TLS renewal lines 15-20 and runbook TLS renewal lines 21-25 apply.",
        'The log at 10:02:11 showed "handshake failed" and at 10:05:00 showed "handshake failed".',
    ],
)
def test_different_references_sharing_a_token_are_not_given_each_others_mentions(
    world: dict[str, Path], reasoning: str
) -> None:
    item, _, _ = inventory(world, reasoning)

    assert listed(item) == [reasoning, reasoning]
    assert (item["occurrence_count"], item["distinct_reference_count"]) == (2, 2)
