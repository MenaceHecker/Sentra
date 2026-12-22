"""The human-run scorer command: order of checks, outputs, privacy and the runtime boundary.

Synthetic keys, records and decisions in temporary directories only.
"""

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from evaluator import loader
from evaluator import score as score_cli
from evaluator import score_records as sr

from tests.scoring_support import (
    ALL_BLOCKS,
    CANARY,
    aid,
    finished,
    good_attempt,
    investigation,
    started,
    write_keys,
    write_sweep,
)

BACKEND = loader.BACKEND_DIR
RECORD_TEXT = "record-text-zq9marker"


@pytest.fixture
def keys_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Counts every read of the answer keys, so the order of checks can be seen."""
    reads: list[str] = []
    real = score_cli.load_answer_keys

    def spy(*args: Any, **kwargs: Any) -> Any:
        reads.append("read")
        return real(*args, **kwargs)

    monkeypatch.setattr(score_cli, "load_answer_keys", spy)
    return reads


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    evaluator_dir = write_keys(tmp_path / "evaluator-private")
    out = tmp_path / "out"
    out.mkdir()
    return {"root": tmp_path, "keys": evaluator_dir, "out": out}


def run(world: dict[str, Path], records: list[Path], *extra: str) -> int:
    return score_cli.main(
        [
            "run",
            "--records",
            *map(str, records),
            "--out-dir",
            str(world["out"]),
            "--evaluator-dir",
            str(world["keys"]),
            *extra,
        ]
    )


def outputs(world: dict[str, Path]) -> dict[str, Any]:
    found = {
        p.name.split(".", 1)[1]: json.loads(p.read_text())
        for p in world["out"].iterdir()
        if p.name.startswith("score-")
    }
    return found


def sweep(world: dict[str, Path], name: str, attempts: list[Any], **kwargs: Any) -> Path:
    return write_sweep(world["root"] / "records", name, attempts, **kwargs)


# --- order of checks: scenarios before records before keys -------------------------------------------------


@pytest.mark.parametrize(
    "scenarios", [["sx-n01"], ["checkout-500s", "sx-n05"], ["nope"], ["checkout-500s", "checkout-500s"]]
)
def test_held_back_unknown_or_repeated_scenarios_are_refused_before_any_key_is_read(
    world: dict[str, Path], keys_read: list[str], capsys: pytest.CaptureFixture[str], scenarios: list[str]
) -> None:
    records = sweep(world, "s1", [good_attempt(1)])

    assert run(world, [records], "--scenarios", *scenarios) == 2

    assert keys_read == [] and not list(world["out"].iterdir())
    assert "REFUSED" in capsys.readouterr().out


def test_a_held_back_scenario_in_the_records_is_refused_before_any_key_is_read(
    world: dict[str, Path], keys_read: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    records = sweep(world, "s1", [(started(aid(1), "sx-n01", split="held_back"), None)])

    assert run(world, [records]) == 1

    assert keys_read == [] and not list(world["out"].iterdir())
    assert "REFUSED" in capsys.readouterr().out


def test_corrupt_records_are_refused_before_any_key_is_read(world: dict[str, Path], keys_read: list[str]) -> None:
    records = sweep(world, "s1", [good_attempt(1)])
    records.write_text(records.read_text().replace('"seq": 2', '"seq": 7'))

    assert run(world, [records]) == 1 and keys_read == []


def test_the_positive_control_a_valid_run_does_read_the_keys_once_and_writes_three_files(
    world: dict[str, Path], keys_read: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    records = sweep(world, "s1", [good_attempt(1), good_attempt(2, "payments-timeout")])

    assert run(world, [records]) == 0

    assert keys_read == ["read"]
    assert sorted(p.name.split(".", 1)[1] for p in world["out"].iterdir()) == [
        "cause-review.json",
        "citation-review.json",
        "scores.json",
    ]
    assert "scored 2 attempt(s)" in capsys.readouterr().out


def test_unfrozen_keys_are_refused_and_nothing_is_written(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    write_keys(world["keys"], frozen=False)

    assert run(world, [sweep(world, "s1", [good_attempt(1)])]) == 1

    assert not list(world["out"].iterdir()) and "not frozen" in capsys.readouterr().out


def test_the_requested_subset_is_scored_and_the_rest_is_counted_as_excluded(world: dict[str, Path]) -> None:
    records = sweep(world, "s1", [good_attempt(1), good_attempt(2, "payments-timeout")])

    assert run(world, [records], "--scenarios", "payments-timeout") == 0

    scores = outputs(world)["scores.json"]
    assert [a["scenario_id"] for a in scores["attempts"]] == ["payments-timeout"]
    assert scores["inputs"]["attempts_excluded_by_selection"] == 1


# --- where things may live, and never overwriting ---------------------------------------------------------------


def test_the_output_directory_and_inputs_must_be_absolute_and_outside_the_repository(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    records = sweep(world, "s1", [good_attempt(1)])
    base = ["run", "--records", str(records), "--evaluator-dir", str(world["keys"])]

    assert score_cli.main([*base, "--out-dir", str(BACKEND)]) == 1  # inside the repository
    assert score_cli.main([*base, "--out-dir", "relative/dir"]) == 1
    assert (
        score_cli.main(
            [
                "run",
                "--records",
                str(BACKEND / "evaluation" / "scenario_manifest.json"),
                "--out-dir",
                str(world["out"]),
                "--evaluator-dir",
                str(world["keys"]),
            ]
        )
        == 1
    )
    assert "REFUSED" in capsys.readouterr().out


def test_output_files_are_private_and_never_overwritten(world: dict[str, Path]) -> None:
    first = score_cli._write_exclusive(world["out"], "x.json", {"a": 1})
    path = world["out"] / first

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(sr.ScoreError):
        score_cli._write_exclusive(world["out"], "x.json", {"a": 2})
    assert json.loads(path.read_text()) == {"a": 1}


def test_a_symlinked_output_name_is_not_followed(world: dict[str, Path]) -> None:
    target = world["root"] / "elsewhere.json"
    target.write_text("keep")
    (world["out"] / "x.json").symlink_to(target)

    with pytest.raises(sr.ScoreError):
        score_cli._write_exclusive(world["out"], "x.json", {"a": 1})
    assert target.read_text() == "keep"


def test_two_runs_write_separate_files_and_the_records_are_untouched(world: dict[str, Path]) -> None:
    records = sweep(world, "s1", [good_attempt(1)])
    before = records.read_bytes()

    assert run(world, [records]) == 0 and run(world, [records]) == 0

    assert len(list(world["out"].iterdir())) == 6 and records.read_bytes() == before


# --- what is written ------------------------------------------------------------------------------------------


def test_the_scores_file_carries_provenance_and_names_the_item_8_blockers(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    records = sweep(world, "s1", [good_attempt(1)])

    assert run(world, [records]) == 0

    scores = outputs(world)["scores.json"]
    assert scores["scorer_version"] == sr.SCORER_VERSION
    assert scores["inputs"]["files"][0]["sha256"] == sr.digest(records.read_bytes())
    assert scores["keys"] == {
        "keys_version": "k1",
        "rubric_version": "r1",
        "manifest_version": scores["keys"]["manifest_version"],
        "frozen": True,
    }
    assert len(scores["method"]["sha256"]) == 64
    assert {b["code"] for b in scores["item8_completion_blockers"]} == {
        "fixture_version_not_comparable",
        "rubric_version_absent_in_records",
    }
    assert scores["attempts"][0]["source_sha256"]
    out = capsys.readouterr().out
    assert (
        "ITEM 8 BLOCKER: fixture_version_not_comparable" in out
        and "ITEM 8 BLOCKER: rubric_version_absent_in_records" in out
    )


def test_no_blocker_is_reported_when_the_records_carry_matching_versions(world: dict[str, Path]) -> None:
    start, end = good_attempt(1, fixture_version="d1")
    end["rubric_version"] = "r1"

    assert run(world, [sweep(world, "s1", [(start, end)])]) == 0

    assert outputs(world)["scores.json"]["item8_completion_blockers"] == []


def test_private_text_is_never_printed(world: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    inv = investigation(f"{RECORD_TEXT} The certificate expired and a memory leak is present.", "see deploy ffff000")
    ok = sweep(world, "s1", [good_attempt(1, inv=inv)])
    assert run(world, [ok]) == 0
    bad = sweep(world, "s2", [good_attempt(2)])
    bad.write_text(bad.read_text().replace('"seq": 2', '"seq": 7'))
    assert run(world, [bad]) == 1
    write_keys(world["keys"], frozen=False)
    assert run(world, [ok]) == 1

    captured = capsys.readouterr()
    for text in (captured.out, captured.err):
        assert CANARY not in text and RECORD_TEXT not in text and "memory leak" not in text


def test_the_scores_file_never_holds_the_true_cause_label(world: dict[str, Path]) -> None:
    assert run(world, [sweep(world, "s1", [good_attempt(1)])]) == 0

    scores_text = next(p for p in world["out"].iterdir() if p.name.endswith(".scores.json")).read_text()
    assert CANARY not in scores_text


# --- review artifacts -------------------------------------------------------------------------------------------


def hedged_attempt(n: int = 1) -> Any:
    summary = "The Critic found that the certificate expired. A memory leak may partly contribute."
    return good_attempt(n, inv=investigation(summary, "Mode B investigators agree."))


def test_a_cause_review_copy_is_anonymised_and_carries_the_key_while_the_originals_stay_in_the_scores(
    world: dict[str, Path],
) -> None:
    assert run(world, [sweep(world, "s1", [hedged_attempt()])]) == 0

    files = outputs(world)
    item = files["cause-review.json"]["items"][0]
    assert item["review_items"] == ["forbidden:0"] and item["anonymization_replacements"] >= 3
    for word in ("Critic", "Mode B", "investigators"):
        assert word not in json.dumps(item["final_text_anonymized"]) and word not in json.dumps(item["flagged"])
    assert CANARY in json.dumps(item["key"])  # the reviewer sees the key
    assert "sweep_id" not in item and "rerun_of" not in item and "status" not in item
    text = next(p for p in world["out"].iterdir() if p.name.endswith(".scores.json")).read_text()
    assert "Critic" in text  # the original is retained unchanged


def test_citation_packets_hold_the_full_candidate_set_and_no_key_material(world: dict[str, Path]) -> None:
    second = "TYPE: runbook\nQUERY: tls\nRESULTS: 1\nDATA:\n\n  DOCUMENT: Rotation  LINES: 10-40\n  Mode C crew text"
    inv = investigation("The certificate expired. See the runbook lines 15-20.", blocks=[*ALL_BLOCKS, second])

    assert run(world, [sweep(world, "s1", [good_attempt(1, inv=inv)])]) == 0

    packets = outputs(world)["citation-review.json"]["packets"]
    assert len(packets) == 1
    runbooks = [b for b in packets[0]["candidate_blocks"] if b["kind"] == "runbook"]
    assert len(runbooks) == 2  # the full set, not a selection
    text = json.dumps(packets)
    assert (
        CANARY not in text
        and "expired certificate" not in text
        and "forbidden" not in text
        and "true_cause" not in text
    )
    assert "Mode C" not in text and "crew" not in text
    assert "scenario_id" not in text


def test_a_run_that_needs_no_review_produces_empty_review_files(world: dict[str, Path]) -> None:
    assert run(world, [sweep(world, "s1", [good_attempt(1)])]) == 0

    files = outputs(world)
    assert files["cause-review.json"]["items"] == [] and files["citation-review.json"]["packets"] == []


# --- decisions are appended, versioned and applied ------------------------------------------------------------------


def decide(
    path: Path,
    attempt_id: str,
    item: str,
    ruling: str,
    reason: str = "the sentence is a hedge, not a claim",
    *extra: str,
) -> int:
    return score_cli.main(
        [
            "decide",
            "--decisions",
            str(path),
            "--kind",
            "cause",
            "--attempt",
            attempt_id,
            "--item",
            item,
            "--ruling",
            ruling,
            "--reason",
            reason,
            *extra,
        ]
    )


def test_a_recorded_decision_changes_the_grade_when_the_run_is_scored_again(world: dict[str, Path]) -> None:
    records = sweep(world, "s1", [hedged_attempt()])
    decisions = world["root"] / "decisions.jsonl"
    assert run(world, [records]) == 0
    assert outputs(world)["scores.json"]["attempts"][0]["accuracy"]["grade"] == "needs-review"
    for p in list(world["out"].iterdir()):
        p.unlink()

    assert decide(decisions, aid(1), "forbidden:0", "not_asserted") == 0
    assert run(world, [records], "--decisions", str(decisions)) == 0

    scores = outputs(world)["scores.json"]
    assert scores["attempts"][0]["accuracy"]["grade"] == "correct"
    assert scores["decisions_history"][0]["reason"] == "the sentence is a hedge, not a claim"


def test_decisions_are_appended_and_a_later_one_supersedes_without_rewriting(
    world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    decisions = world["root"] / "decisions.jsonl"
    assert decide(decisions, aid(1), "forbidden:0", "not_asserted") == 0
    first_bytes = decisions.read_bytes()
    first_id = json.loads(first_bytes.splitlines()[0])["decision_id"]

    assert (
        decide(decisions, aid(1), "forbidden:0", "asserted", "on a second look it is a claim", "--supersedes", first_id)
        == 0
    )

    assert decisions.read_bytes().startswith(first_bytes)
    current, history = sr.load_decisions(decisions)
    assert len(history) == 2 and current[(aid(1), "forbidden:0")]["ruling"] == "asserted"
    assert history[1]["supersedes"] == first_id
    assert stat.S_IMODE(decisions.stat().st_mode) == 0o600
    assert "on a second look" not in capsys.readouterr().out  # reasons are never echoed


def test_a_bad_ruling_attempt_id_reason_or_supersede_target_is_refused(world: dict[str, Path]) -> None:
    decisions = world["root"] / "decisions.jsonl"

    assert decide(decisions, aid(1), "forbidden:0", "maybe") == 2
    assert decide(decisions, "not-an-id", "forbidden:0", "asserted") == 2
    assert decide(decisions, aid(1), "forbidden:0", "asserted", "  ") == 2
    assert decide(decisions, aid(1), "forbidden:0", "asserted", "why", "--supersedes", "nope") == 2
    assert not decisions.exists()


def test_a_decisions_file_inside_the_repository_is_refused() -> None:
    assert decide(BACKEND / "decisions.jsonl", aid(1), "forbidden:0", "asserted") == 2
    assert not (BACKEND / "decisions.jsonl").exists()


def test_a_malformed_decisions_file_is_refused_when_scoring(world: dict[str, Path]) -> None:
    bad = world["root"] / "decisions.jsonl"
    bad.write_text("not json\n")

    assert run(world, [sweep(world, "s1", [good_attempt(1)])], "--decisions", str(bad)) == 1


# --- prices ----------------------------------------------------------------------------------------------------


def test_a_price_table_is_applied_and_a_malformed_one_is_refused(world: dict[str, Path]) -> None:
    prices = world["root"] / "prices.json"
    prices.write_text(
        json.dumps(
            {"read_on": "2026-12-01", "unit": "per_million_tokens", "models": {"model-x": {"input": 3, "output": 15}}}
        )
    )
    records = sweep(world, "s1", [good_attempt(1)])

    assert run(world, [records], "--prices", str(prices)) == 0
    assert outputs(world)["scores.json"]["attempts"][0]["cost"]["cost"] == 0.039

    prices.write_text(json.dumps({"read_on": "x", "unit": "per_token", "models": {}}))
    assert run(world, [records], "--prices", str(prices)) == 1


# --- the runtime boundary ---------------------------------------------------------------------------------------

FORBIDDEN_IMPORTS = {
    "app",
    "httpx",
    "requests",
    "sqlalchemy",
    "socket",
    "subprocess",
    "urllib",
    "anthropic",
    "openai",
    "psycopg2",
}
SCORER_FILES = ["score.py", "score_records.py", "score_text.py", "score_citations.py"]


def forbidden_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            if name.split(".")[0] in FORBIDDEN_IMPORTS or name == "evaluation.collection":
                found.append(name)
    return found


def test_the_scorer_imports_no_runtime_database_http_or_model_module() -> None:
    for name in SCORER_FILES:
        assert forbidden_imports(BACKEND / "evaluator" / name) == [], name


def test_the_import_scanner_finds_a_violation_when_there_is_one(tmp_path: Path) -> None:
    planted = tmp_path / "bad.py"
    planted.write_text(
        "import httpx\nfrom app.db import engine\nfrom evaluation.collection import run_sweep\nimport json\n"
    )

    assert forbidden_imports(planted) == ["httpx", "app.db", "evaluation.collection"]


def test_importing_the_scorer_loads_no_runtime_module() -> None:
    probe = (
        "import sys\nimport evaluator.score\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in {'app', 'httpx', 'sqlalchemy', 'anthropic'} "
        "or m == 'evaluation.collection')\nprint(bad)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0 and result.stdout.strip() == "[]"


def test_the_import_probe_would_see_a_runtime_module_if_one_were_loaded() -> None:
    probe = "import sys\nimport app.config\nprint(any(m.split('.')[0] == 'app' for m in sys.modules))\n"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "True"


def test_a_failed_attempt_is_scored_through_the_command_and_kept(world: dict[str, Path]) -> None:
    failed = (started(aid(1), "checkout-500s"), finished(aid(1), "checkout-500s", status="investigation_failed"))
    records = sweep(world, "s1", [failed, good_attempt(2, verified=True)])

    assert run(world, [records]) == 0

    scores = outputs(world)["scores.json"]
    assert [a["status"] for a in scores["attempts"]] == ["investigation_failed", "completed"]
    assert scores["summary"]["overall"]["n"] == 2 and scores["summary"]["overall"]["strictly_correct"] == 1


# --- review round 1 --------------------------------------------------------------------------------------


def chain(exc: BaseException | None) -> list[BaseException]:
    found: list[BaseException] = []
    while exc is not None and exc not in found:
        found.append(exc)
        exc = exc.__cause__ or exc.__context__
    return found


def test_a_failed_output_write_raises_a_sanitised_error_with_no_chained_exception(world: dict[str, Path]) -> None:
    secret = "private-file-name-zq9"
    (world["out"] / secret).write_text("exists")

    with pytest.raises(sr.ScoreError) as raised:
        score_cli._write_exclusive(world["out"], secret, {"a": 1})

    assert chain(raised.value) == [raised.value]
    assert raised.value.__suppress_context__ is False or raised.value.__context__ is None
    assert secret not in str(raised.value) and raised.value.__context__ is None and raised.value.__cause__ is None


def test_no_scorer_error_carries_an_underlying_exception(world: dict[str, Path]) -> None:
    bad_records = sweep(world, "s1", [good_attempt(1)])
    bad_records.write_text("{broken")
    undecodable = world["root"] / "decisions.jsonl"
    undecodable.write_bytes(b"\xff\xfe\n")
    prices = world["root"] / "prices.json"
    prices.write_text("{not json")
    problems = [
        lambda: sr.load_sweeps([bad_records], score_cli.load_manifest()),
        lambda: sr.load_decisions(undecodable),
        lambda: score_cli._load_prices(str(prices)),
        lambda: score_cli._outside_repo(str(world["root"] / "missing"), want="file", what="x"),
    ]
    for problem in problems:
        with pytest.raises((sr.ScoreError, loader.EvaluatorError)) as raised:
            problem()
        assert raised.value.__context__ is None and raised.value.__cause__ is None, raised.value


def test_a_short_write_is_finished_and_a_write_that_makes_no_progress_is_an_error(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.write

    def one_byte(fd: int, data: Any) -> int:
        return real(fd, bytes(data)[:1])

    monkeypatch.setattr(score_cli.os, "write", one_byte)
    score_cli._write_exclusive(world["out"], "short.json", {"a": "b" * 50})
    decisions = world["root"] / "decisions.jsonl"
    assert decide(decisions, aid(1), "forbidden:0", "asserted") == 0
    assert json.loads((world["out"] / "short.json").read_text()) == {"a": "b" * 50}
    assert json.loads(decisions.read_text())["ruling"] == "asserted"  # the whole line, not a prefix

    monkeypatch.setattr(score_cli.os, "write", lambda fd, data: 0)
    with pytest.raises(sr.ScoreError):
        score_cli._write_exclusive(world["out"], "stuck.json", {"a": 1})
    assert decide(world["root"] / "other.jsonl", aid(1), "forbidden:0", "asserted") == 1


def test_the_scores_file_carries_the_full_price_table_so_costs_can_be_reproduced(world: dict[str, Path]) -> None:
    prices = world["root"] / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "read_on": "2026-12-01",
                "unit": "per_million_tokens",
                "currency": "EUR",
                "models": {"model-x": {"input": 3, "output": 15}},
            }
        )
    )

    assert run(world, [sweep(world, "s1", [good_attempt(1)])], "--prices", str(prices)) == 0

    table = outputs(world)["scores.json"]["price_table"]
    assert table["models"] == {"model-x": {"input": 3, "output": 15}}
    assert (table["unit"], table["currency"], table["read_on"]) == ("per_million_tokens", "EUR", "2026-12-01")
    assert "1,000,000" in table["formula"]


def test_a_held_back_scenario_in_a_plan_is_refused_before_any_key_is_read(
    world: dict[str, Path], keys_read: list[str]
) -> None:
    records = sweep(world, "s1", [good_attempt(1)], plan=[("checkout-500s", 1), ("sx-n01", 1)])

    assert run(world, [records]) == 1 and keys_read == []


def test_a_decision_with_a_semantic_forbidden_ruling_is_accepted_by_the_command(world: dict[str, Path]) -> None:
    decisions = world["root"] / "decisions.jsonl"

    assert decide(decisions, aid(1), "semantic", "forbidden:0") == 0
    assert decide(decisions, aid(1), "forbidden:0", "forbidden:0") == 2
    assert len(decisions.read_text().splitlines()) == 1


def test_a_run_with_unverified_versions_is_reported_as_provisional(world: dict[str, Path]) -> None:
    assert run(world, [sweep(world, "s1", [good_attempt(1)])]) == 0
    unverified = outputs(world)["scores.json"]["summary"]["overall"]
    for p in list(world["out"].iterdir()):
        p.unlink()
    assert run(world, [sweep(world, "s2", [good_attempt(2, verified=True)])]) == 0
    verified = outputs(world)["scores.json"]["summary"]["overall"]

    assert (unverified["strictly_correct"], unverified["strictly_correct_provisional"]) == (0, 1)
    assert (verified["strictly_correct"], verified["strictly_correct_provisional"]) == (1, 0)
