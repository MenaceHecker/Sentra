"""Tests for the evaluator-only key and decision loaders (backend/evaluator/).

Every artifact here is synthetic and built in a temporary directory. Nothing
reads a real key, a real decision, or any file outside what the test writes.
The canary string marks values that must never show up in an error message.
"""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from evaluator import loader
from evaluator.loader import (
    DECISIONS_FILE,
    KEYS_FILE,
    MAX_FILE_BYTES,
    REPO_ROOT,
    EvaluatorError,
    load_answer_keys,
    load_development_decisions,
    load_manifest,
    resolve_external_dir,
    validate_directory,
)
from evaluator.validate import main as validate_main

CANARY = "zq9canary-private-value"
MANIFEST = load_manifest()


def good_key(scenario_id: str, canary: str = "") -> dict[str, Any]:
    return {
        "scenario_id": scenario_id,
        "key_version": 1,
        "rubric_version": "r1",
        "fixture_version": "d1",
        "true_cause": {"label": f"cause {scenario_id}{canary}", "match": [f"true phrase {scenario_id}{canary}"]},
        "forbidden_causes": [{"label": f"false {scenario_id}", "match": [f"false phrase {scenario_id}"]}],
        "area_terms": [f"area {scenario_id}"],
        "origin_service": "checkout-service",
        "symptom_services": ["payments-service"],
        "unrelated_deploy_phrases": [],
        "rubric_requirements": [f"requirement {scenario_id}"],
    }


def good_keyset(canary: str = "") -> dict[str, Any]:
    return {
        "schema": "sentra-answer-keys/1",
        "keys_version": "k1",
        "rubric_version": "r1",
        "manifest_version": MANIFEST.version,
        "frozen": True,
        "keys": [good_key(i, canary) for i in MANIFEST.all_ids],
    }


def good_decisions() -> dict[str, Any]:
    decisions = []
    for scenario_id in MANIFEST.new_development_ids:
        decision: dict[str, Any] = {
            "scenario_id": scenario_id,
            "realised_candidate": "A",
            "forbidden_candidates": ["B"],
            "unrelated_deploys": [],
        }
        if scenario_id in loader.TWO_SERVICE_ORIGINS:
            decision["origin_service"] = loader.TWO_SERVICE_ORIGINS[scenario_id]["A"]
        decisions.append(decision)
    return {
        "schema": "sentra-development-decisions/1",
        "decisions_version": "d1",
        "manifest_version": MANIFEST.version,
        "frozen": True,
        "decisions": decisions,
    }


@pytest.fixture
def evaluator_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "evaluator-private"
    directory.mkdir()
    (directory / KEYS_FILE).write_text(json.dumps(good_keyset()))
    (directory / DECISIONS_FILE).write_text(json.dumps(good_decisions()))
    return directory


def write(directory: Path, name: str, content: Any) -> None:
    path = directory / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif isinstance(content, str):
        path.write_text(content)
    else:
        path.write_text(json.dumps(content))


# ---------------------------------------------------------------------------
# The valid case
# ---------------------------------------------------------------------------


def test_a_valid_directory_loads_and_covers_the_manifest(evaluator_dir: Path) -> None:
    keyset = load_answer_keys(evaluator_dir, require_frozen=True)
    decisions = load_development_decisions(evaluator_dir, require_frozen=True)

    assert [key.scenario_id for key in keyset.keys] == list(MANIFEST.all_ids)
    assert len(MANIFEST.all_ids) == 15
    assert [d.scenario_id for d in decisions.decisions] == list(MANIFEST.new_development_ids)
    assert len(MANIFEST.new_development_ids) == 4
    report = validate_directory(evaluator_dir, require_frozen=True)
    assert (report.key_count, report.decision_count, report.frozen) == (15, 4, True)


def test_loaded_keys_are_immutable(evaluator_dir: Path) -> None:
    keyset = load_answer_keys(evaluator_dir)

    with pytest.raises(Exception, match="frozen"):
        keyset.keys[0].key_version = 2  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Answer-key schema and coverage
# ---------------------------------------------------------------------------


def _edit_key(index: int, edit: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def apply(data: dict[str, Any]) -> dict[str, Any]:
        edit(data["keys"][index])
        return data

    return apply


def _edit_top(edit: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def apply(data: dict[str, Any]) -> dict[str, Any]:
        edit(data)
        return data

    return apply


KEY_MUTATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "missing_key": _edit_top(lambda d: d["keys"].pop()),
    "duplicate_key": _edit_top(lambda d: d["keys"].append(dict(d["keys"][0]))),
    "extra_key": _edit_top(lambda d: d["keys"].append(good_key("not-in-the-manifest"))),
    "unknown_top_field": _edit_top(lambda d: d.update({f"extra-{CANARY}": 1})),
    "unknown_key_field": _edit_key(0, lambda k: k.update({f"extra-{CANARY}": CANARY})),
    "unknown_cause_field": _edit_key(0, lambda k: k["true_cause"].update({"note": CANARY})),
    "missing_field": _edit_key(0, lambda k: k.pop("origin_service")),
    "wrong_schema_id": _edit_top(lambda d: d.update({"schema": CANARY})),
    "version_as_bool": _edit_key(0, lambda k: k.update({"key_version": True})),
    "version_as_string": _edit_key(0, lambda k: k.update({"key_version": CANARY})),
    "version_as_float": _edit_key(0, lambda k: k.update({"key_version": 1.5})),
    "version_zero": _edit_key(0, lambda k: k.update({"key_version": 0})),
    "frozen_as_string": _edit_top(lambda d: d.update({"frozen": CANARY})),
    "match_not_a_list": _edit_key(0, lambda k: k["true_cause"].update({"match": CANARY})),
    "empty_match": _edit_key(0, lambda k: k["true_cause"].update({"match": []})),
    "blank_phrase": _edit_key(0, lambda k: k["true_cause"].update({"match": ["   "]})),
    "no_forbidden_causes": _edit_key(0, lambda k: k.update({"forbidden_causes": []})),
    "empty_label": _edit_key(0, lambda k: k["true_cause"].update({"label": ""})),
    "no_requirements": _edit_key(0, lambda k: k.update({"rubric_requirements": []})),
    "no_area_terms": _edit_key(0, lambda k: k.update({"area_terms": []})),
    "unknown_origin_service": _edit_key(0, lambda k: k.update({"origin_service": CANARY})),
    "unknown_symptom_service": _edit_key(0, lambda k: k.update({"symptom_services": [CANARY]})),
    "origin_listed_as_symptom": _edit_key(0, lambda k: k.update({"symptom_services": ["checkout-service"]})),
    "manifest_version_mismatch": _edit_top(lambda d: d.update({"manifest_version": MANIFEST.version + 1})),
    "rubric_version_mismatch": _edit_key(0, lambda k: k.update({"rubric_version": "something-else"})),
    "shared_true_and_forbidden_phrase": _edit_key(
        0, lambda k: k["forbidden_causes"][0]["match"].append(k["true_cause"]["match"][0].upper())
    ),
}


@pytest.mark.parametrize("name", sorted(KEY_MUTATIONS))
def test_an_invalid_key_file_is_refused_without_repeating_any_value(evaluator_dir: Path, name: str) -> None:
    write(evaluator_dir, KEYS_FILE, KEY_MUTATIONS[name](good_keyset()))

    with pytest.raises(EvaluatorError) as caught:
        load_answer_keys(evaluator_dir)

    message = str(caught.value)
    assert CANARY not in message and "zq9canary" not in message
    assert KEYS_FILE in message


def test_a_key_set_that_is_not_frozen_is_only_refused_when_frozen_is_required(evaluator_dir: Path) -> None:
    data = good_keyset()
    data["frozen"] = False
    write(evaluator_dir, KEYS_FILE, data)

    load_answer_keys(evaluator_dir)  # drafting is fine
    with pytest.raises(EvaluatorError, match="not frozen"):
        load_answer_keys(evaluator_dir, require_frozen=True)


def test_private_values_in_a_valid_key_never_appear_in_a_coverage_error(evaluator_dir: Path) -> None:
    data = good_keyset(canary=CANARY)
    data["keys"].pop()  # valid values, but one key missing
    write(evaluator_dir, KEYS_FILE, data)

    with pytest.raises(EvaluatorError) as caught:
        load_answer_keys(evaluator_dir)

    assert "no key for scenarios" in str(caught.value)
    assert "zq9canary" not in str(caught.value)


# ---------------------------------------------------------------------------
# Strict JSON
# ---------------------------------------------------------------------------


STRICT_JSON_CASES: dict[str, str | bytes] = {
    "duplicate_key": '{"schema": "a", "schema": "b"}',
    "nan": '{"keys_version": NaN}',
    "infinity": '{"keys_version": Infinity}',
    "negative_infinity": '{"keys_version": -Infinity}',
    "array_at_top": "[]",
    "string_at_top": '"just a string"',
    "truncated": '{"schema": "sentra-answer-keys/1", "keys": [',
    "trailing_garbage": json.dumps(good_keyset()) + " garbage",
    "not_utf8": b"\xff\xfe\x00 not utf-8",
    "empty": "",
}


@pytest.mark.parametrize("name", sorted(STRICT_JSON_CASES))
def test_files_must_be_strict_json(evaluator_dir: Path, name: str) -> None:
    write(evaluator_dir, KEYS_FILE, STRICT_JSON_CASES[name])

    with pytest.raises(EvaluatorError) as caught:
        load_answer_keys(evaluator_dir)

    assert KEYS_FILE in str(caught.value)


def test_a_duplicate_key_inside_a_valid_looking_file_is_refused(evaluator_dir: Path) -> None:
    text = json.dumps(good_keyset())
    write(evaluator_dir, KEYS_FILE, text.replace('"frozen": true', '"frozen": true, "frozen": false', 1))

    with pytest.raises(EvaluatorError, match="strict JSON"):
        load_answer_keys(evaluator_dir)


def test_an_oversized_file_is_refused_before_it_is_parsed(evaluator_dir: Path) -> None:
    write(evaluator_dir, KEYS_FILE, " " * (MAX_FILE_BYTES + 1))

    with pytest.raises(EvaluatorError, match="limit"):
        load_answer_keys(evaluator_dir)


def test_a_missing_file_is_refused(evaluator_dir: Path) -> None:
    (evaluator_dir / KEYS_FILE).unlink()

    with pytest.raises(EvaluatorError, match="missing or unreadable"):
        load_answer_keys(evaluator_dir)


# ---------------------------------------------------------------------------
# Development decisions
# ---------------------------------------------------------------------------


def _edit_decision(index: int, edit: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def apply(data: dict[str, Any]) -> dict[str, Any]:
        edit(data["decisions"][index])
        return data

    return apply


TWO_SERVICE_INDEX = MANIFEST.new_development_ids.index("sx-n09")

DECISION_MUTATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "missing_decision": _edit_top(lambda d: d["decisions"].pop()),
    "duplicate_decision": _edit_top(lambda d: d["decisions"].append(dict(d["decisions"][0]))),
    "decision_for_an_existing_scenario": _edit_top(
        lambda d: d["decisions"].append({**d["decisions"][0], "scenario_id": "checkout-500s"})
    ),
    "decision_for_a_held_back_scenario": _edit_top(
        lambda d: d["decisions"].append({**d["decisions"][0], "scenario_id": "sx-n01"})
    ),
    "unknown_field": _edit_decision(0, lambda x: x.update({f"extra-{CANARY}": CANARY})),
    "candidate_not_a_letter_a_to_c": _edit_decision(0, lambda x: x.update({"realised_candidate": CANARY})),
    "candidate_lowercase": _edit_decision(0, lambda x: x.update({"realised_candidate": "a"})),
    "forbids_its_own_candidate": _edit_decision(0, lambda x: x.update({"forbidden_candidates": ["A"]})),
    "repeats_a_forbidden_candidate": _edit_decision(0, lambda x: x.update({"forbidden_candidates": ["B", "B"]})),
    "deploy_related_as_string": _edit_decision(0, lambda x: x.update({"deploy_related": "yes"})),
    "two_service_without_origin": _edit_decision(TWO_SERVICE_INDEX, lambda x: x.pop("origin_service")),
    "two_service_origin_disagrees": _edit_decision(
        TWO_SERVICE_INDEX, lambda x: x.update({"origin_service": "payments-service"})
    ),
    "origin_not_a_service": _edit_decision(TWO_SERVICE_INDEX, lambda x: x.update({"origin_service": CANARY})),
    "manifest_version_mismatch": _edit_top(lambda d: d.update({"manifest_version": MANIFEST.version + 1})),
    "wrong_schema_id": _edit_top(lambda d: d.update({"schema": CANARY})),
}


@pytest.mark.parametrize("name", sorted(DECISION_MUTATIONS))
def test_an_invalid_decisions_file_is_refused_without_repeating_any_value(evaluator_dir: Path, name: str) -> None:
    write(evaluator_dir, DECISIONS_FILE, DECISION_MUTATIONS[name](good_decisions()))

    with pytest.raises(EvaluatorError) as caught:
        load_development_decisions(evaluator_dir)

    assert CANARY not in str(caught.value)
    assert DECISIONS_FILE in str(caught.value)


def test_the_two_service_origin_must_match_the_chosen_candidate(evaluator_dir: Path) -> None:
    for candidate, service in loader.TWO_SERVICE_ORIGINS["sx-n09"].items():
        data = good_decisions()
        data["decisions"][TWO_SERVICE_INDEX].update(
            {
                "realised_candidate": candidate,
                "origin_service": service,
                "forbidden_candidates": [c for c in "ABC" if c != candidate][:1],
            }
        )
        write(evaluator_dir, DECISIONS_FILE, data)
        load_development_decisions(evaluator_dir)  # every consistent pairing is accepted


def test_a_key_that_disagrees_with_a_decision_about_the_origin_is_caught_across_the_files(evaluator_dir: Path) -> None:
    keys = good_keyset()
    for key in keys["keys"]:
        if key["scenario_id"] == "sx-n09":
            key["origin_service"] = "payments-service"  # the decision says checkout-service
            key["symptom_services"] = ["checkout-service"]
    write(evaluator_dir, KEYS_FILE, keys)

    with pytest.raises(EvaluatorError, match="sx-n09"):
        validate_directory(evaluator_dir)


# ---------------------------------------------------------------------------
# Where the files may live
# ---------------------------------------------------------------------------


def test_with_nothing_configured_loading_fails_and_there_is_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(loader.ENV_VAR, raising=False)

    with pytest.raises(EvaluatorError, match="no default"):
        load_answer_keys()
    with pytest.raises(EvaluatorError, match="no default"):
        validate_directory()


def test_no_key_or_decision_file_exists_anywhere_in_the_repository() -> None:
    found = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in {".git", ".venv", "venv", "node_modules", "__pycache__", ".next"}]
        found += [os.path.join(root, f) for f in files if f in {KEYS_FILE, DECISIONS_FILE}]
    assert found == []


def test_the_environment_variable_is_used_when_no_directory_is_passed(
    evaluator_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(loader.ENV_VAR, str(evaluator_dir))

    assert len(load_answer_keys().keys) == 15


@pytest.mark.parametrize("raw", ["relative/path", "./here", "~nobody-such-user/keys"])
def test_a_relative_directory_is_refused(raw: str) -> None:
    with pytest.raises(EvaluatorError):
        resolve_external_dir(raw)


def test_a_missing_directory_or_a_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(EvaluatorError, match="does not exist"):
        resolve_external_dir(tmp_path / "nope")
    a_file = tmp_path / "file.json"
    a_file.write_text("{}")
    with pytest.raises(EvaluatorError, match="not a directory"):
        resolve_external_dir(a_file)


def test_a_directory_inside_the_repository_is_refused_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def must_not_read(self: Path, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("a file was read from inside the repository")

    monkeypatch.setattr(Path, "read_bytes", must_not_read)
    monkeypatch.setattr(Path, "read_text", must_not_read)

    for inside in (REPO_ROOT, REPO_ROOT / "docs", loader.BACKEND_DIR / "evaluation"):
        with pytest.raises(EvaluatorError, match="inside the repository"):
            load_answer_keys(inside)


def test_a_symlink_that_leads_into_the_repository_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "looks-external"
    link.symlink_to(REPO_ROOT / "docs", target_is_directory=True)

    with pytest.raises(EvaluatorError, match="inside the repository"):
        resolve_external_dir(link)


def test_a_symlink_to_an_external_directory_is_accepted(evaluator_dir: Path, tmp_path: Path) -> None:
    link = tmp_path / "link-to-private"
    link.symlink_to(evaluator_dir, target_is_directory=True)

    assert resolve_external_dir(link) == evaluator_dir.resolve()
    assert len(load_answer_keys(link).keys) == 15


# ---------------------------------------------------------------------------
# The human-run CLI
# ---------------------------------------------------------------------------


def test_the_cli_reports_a_valid_directory(evaluator_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert validate_main(["--dir", str(evaluator_dir), "--require-frozen"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("OK")
    assert "keys: 15" in out and "development decisions: 4" in out and "frozen: yes" in out


def test_the_cli_fails_on_an_invalid_directory_and_prints_no_private_value(
    evaluator_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = good_keyset(canary=CANARY)
    data["keys"][0]["key_version"] = CANARY
    data["keys"][1][f"extra-{CANARY}"] = CANARY
    write(evaluator_dir, KEYS_FILE, data)

    assert validate_main(["--dir", str(evaluator_dir)]) == 1

    out = capsys.readouterr().out
    assert out.startswith("INVALID")
    assert "zq9canary" not in out


def test_the_cli_fails_when_frozen_is_required_and_not_met(
    evaluator_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = good_decisions()
    data["frozen"] = False
    write(evaluator_dir, DECISIONS_FILE, data)

    assert validate_main(["--dir", str(evaluator_dir)]) == 0
    assert validate_main(["--dir", str(evaluator_dir), "--require-frozen"]) == 1
    assert "not frozen" in capsys.readouterr().out


def test_the_cli_fails_with_nothing_configured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(loader.ENV_VAR, raising=False)

    assert validate_main([]) == 1
    assert "no evaluator directory configured" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Review round 1: file symlinks, exception chains, CLI output, fixture provenance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [KEYS_FILE, DECISIONS_FILE])
def test_an_artifact_file_that_is_a_symlink_into_the_repository_is_refused_unread(
    evaluator_dir: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (evaluator_dir / name).unlink()
    (evaluator_dir / name).symlink_to(REPO_ROOT / "docs" / "plans.md")
    original = Path.read_bytes

    def guard(self: Path) -> bytes:
        assert "plans.md" not in str(self), "the repository file was read"
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", guard)

    loader_call = load_answer_keys if name == KEYS_FILE else load_development_decisions
    with pytest.raises(EvaluatorError, match="inside the repository"):
        loader_call(evaluator_dir)


@pytest.mark.parametrize("name", [KEYS_FILE, DECISIONS_FILE])
def test_an_artifact_file_that_is_a_symlink_elsewhere_outside_the_directory_is_refused(
    evaluator_dir: Path, tmp_path: Path, name: str
) -> None:
    elsewhere = tmp_path / "somewhere-else.json"
    elsewhere.write_text((evaluator_dir / name).read_text())
    (evaluator_dir / name).unlink()
    (evaluator_dir / name).symlink_to(elsewhere)

    loader_call = load_answer_keys if name == KEYS_FILE else load_development_decisions
    with pytest.raises(EvaluatorError, match="outside the evaluator directory"):
        loader_call(evaluator_dir)


def test_an_artifact_that_is_a_directory_is_refused(evaluator_dir: Path) -> None:
    (evaluator_dir / KEYS_FILE).unlink()
    (evaluator_dir / KEYS_FILE).mkdir()

    with pytest.raises(EvaluatorError, match="not a regular file"):
        load_answer_keys(evaluator_dir)


def _chain(error: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def _private_failures(evaluator_dir: Path) -> dict[str, Any]:
    """Each way a file with private text can fail to load: schema, JSON syntax, duplicates, bad bytes."""
    bad_schema = good_keyset(canary=CANARY)
    bad_schema["keys"][0]["key_version"] = CANARY
    bad_schema["keys"][1][f"extra-{CANARY}"] = CANARY
    return {
        "schema": json.dumps(bad_schema),
        "syntax": '{"keys_version": "' + CANARY + '", }',
        "duplicate": '{"a": "' + CANARY + '", "a": 1}',
        "nan": '{"a": NaN, "b": "' + CANARY + '"}',
        "bytes": b'{"a": "' + CANARY.encode() + b'\xff"}',
    }


@pytest.mark.parametrize("case", ["schema", "syntax", "duplicate", "nan", "bytes"])
def test_no_exception_in_the_whole_chain_holds_or_shows_a_private_value(evaluator_dir: Path, case: str) -> None:
    import traceback

    write(evaluator_dir, KEYS_FILE, _private_failures(evaluator_dir)[case])

    with pytest.raises(EvaluatorError) as caught:
        load_answer_keys(evaluator_dir)

    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    for link in _chain(error):
        assert CANARY not in repr(link) and CANARY not in str(link)
        assert all(CANARY not in repr(arg) for arg in link.args)
    rendered = "".join(traceback.format_exception(error))
    assert CANARY not in rendered


def test_the_chain_check_is_live_a_leaky_chain_would_be_caught() -> None:
    """Positive control: an exception that does chain a private-carrying one is found by the same walk."""
    try:
        try:
            raise ValueError(CANARY)
        except ValueError as inner:
            raise EvaluatorError("clean message") from inner
    except EvaluatorError as outer:
        assert any(CANARY in str(link) for link in _chain(outer))


def test_the_cli_success_output_shows_no_text_from_the_files(
    evaluator_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = good_keyset()
    data["keys_version"] = f"k-{CANARY}"
    data["rubric_version"] = f"r-{CANARY}"
    for key in data["keys"]:
        key["rubric_version"] = f"r-{CANARY}"
    write(evaluator_dir, KEYS_FILE, data)

    assert validate_main(["--dir", str(evaluator_dir)]) == 0

    out = capsys.readouterr().out
    assert out.startswith("OK") and CANARY not in out and "version" not in out


def test_a_key_must_carry_a_public_fixture_version(evaluator_dir: Path) -> None:
    data = good_keyset()
    del data["keys"][0]["fixture_version"]
    write(evaluator_dir, KEYS_FILE, data)
    with pytest.raises(EvaluatorError, match="fixture_version: missing"):
        load_answer_keys(evaluator_dir)

    for bad in ("has spaces", f"free text {CANARY}", "", "x" * 65):
        data = good_keyset()
        data["keys"][0]["fixture_version"] = bad
        write(evaluator_dir, KEYS_FILE, data)
        with pytest.raises(EvaluatorError) as caught:
            load_answer_keys(evaluator_dir)
        assert CANARY not in str(caught.value)


def test_a_key_graded_against_a_different_fixture_than_the_decisions_built_is_caught(evaluator_dir: Path) -> None:
    data = good_keyset()
    index = MANIFEST.all_ids.index(MANIFEST.new_development_ids[0])
    data["keys"][index]["fixture_version"] = "d0"
    write(evaluator_dir, KEYS_FILE, data)

    assert load_answer_keys(evaluator_dir)  # each file is fine alone
    with pytest.raises(EvaluatorError, match=f"{MANIFEST.new_development_ids[0]}.*fixture_version"):
        validate_directory(evaluator_dir)


def test_decisions_version_must_be_a_public_identifier(evaluator_dir: Path) -> None:
    data = good_decisions()
    data["decisions_version"] = f"free text {CANARY}"
    write(evaluator_dir, DECISIONS_FILE, data)

    with pytest.raises(EvaluatorError) as caught:
        load_development_decisions(evaluator_dir)
    assert CANARY not in str(caught.value)


# ---------------------------------------------------------------------------
# Review round 2: duplicate ids, and the chain for every error path
# ---------------------------------------------------------------------------


def test_duplicate_unknown_ids_are_only_counted_never_shown(
    evaluator_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = good_keyset()
    for _ in range(2):
        extra = good_key(f"{CANARY}-id")
        keys["keys"].append(extra)
    write(evaluator_dir, KEYS_FILE, keys)
    decisions = good_decisions()
    for _ in range(2):
        decisions["decisions"].append({**decisions["decisions"][0], "scenario_id": f"{CANARY}-dec"})
    write(evaluator_dir, DECISIONS_FILE, decisions)

    with pytest.raises(EvaluatorError, match=r"duplicate keys for scenarios and 1 id\(s\) not in the manifest") as k:
        load_answer_keys(evaluator_dir)
    with pytest.raises(EvaluatorError, match=r"duplicate decisions for scenarios and 1 id\(s\)") as d:
        load_development_decisions(evaluator_dir)
    assert validate_main(["--dir", str(evaluator_dir)]) == 1

    assert CANARY not in str(k.value) and CANARY not in str(d.value)
    assert CANARY not in capsys.readouterr().out


def test_a_duplicated_public_id_is_still_named(evaluator_dir: Path) -> None:
    keys = good_keyset()
    keys["keys"].append(good_key(MANIFEST.all_ids[0]))
    write(evaluator_dir, KEYS_FILE, keys)

    with pytest.raises(EvaluatorError, match=MANIFEST.all_ids[0]):
        load_answer_keys(evaluator_dir)


def _assert_clean_chain(error: BaseException) -> None:
    assert error.__cause__ is None and error.__context__ is None


def test_no_error_path_in_the_loader_chains_an_underlying_exception(
    evaluator_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import evaluator.loader as module

    def raising(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError(CANARY)

    for call in (
        lambda: module.load_manifest(tmp_path / "missing.json"),
        lambda: module.resolve_external_dir(tmp_path / "does-not-exist"),
        lambda: module.artifact_path(evaluator_dir, "absent.json"),
    ):
        with pytest.raises(EvaluatorError) as caught:
            call()
        _assert_clean_chain(caught.value)

    shaped = tmp_path / "shape.json"
    shaped.write_text('{"scenarios": [{"id": 1}], "manifest_version": "x"}')
    with pytest.raises(EvaluatorError, match="unexpected shape") as caught:
        module.load_manifest(shaped)
    _assert_clean_chain(caught.value)

    monkeypatch.setattr(Path, "expanduser", raising)
    with pytest.raises(EvaluatorError, match="expanded") as caught:
        module.resolve_external_dir("~someone")
    _assert_clean_chain(caught.value)
    monkeypatch.undo()

    monkeypatch.setattr(Path, "resolve", raising)
    with pytest.raises(EvaluatorError) as caught:
        module.artifact_path(evaluator_dir, KEYS_FILE)
    _assert_clean_chain(caught.value)
    with pytest.raises(EvaluatorError) as caught:
        module.resolve_external_dir(evaluator_dir)
    _assert_clean_chain(caught.value)
