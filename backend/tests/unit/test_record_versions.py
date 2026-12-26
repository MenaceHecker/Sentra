"""Versions recorded at collection reach the scorer's provenance checks (TASKS.md item 10). Synthetic keys and
records only."""

import argparse
from typing import Any

import pytest
from evaluation.collection import declared_version
from evaluator import score_records as sr
from evaluator.schemas import AnswerKey

from tests.scoring_support import good_attempt, key_for, keyset


def provenance(
    *,
    rubric: Any = "r1",
    fixture: Any = "d1",
    historical: bool = False,
    finished_rubric: Any = None,
    key_rubric: str = "r1",
) -> dict[str, Any]:
    """A run as collection writes it: the rubric version on the start record, the fixture version under setup."""
    start, end = good_attempt(1, fixture_version=fixture)
    if not historical:
        start["rubric_version"] = rubric
    if finished_rubric is not None:
        end["rubric_version"] = finished_rubric
    keys = keyset()
    key = AnswerKey.model_validate({**key_for("checkout-500s"), "rubric_version": key_rubric})
    ctx = sr.Context(keys={"checkout-500s": key}, keyset=type("K", (), keys), decisions={}, prices=None, foreign={})
    row = sr.score_attempt(sr.Attempt(start["attempt_id"], "checkout-500s", 1, "s", 1, start, end, None), ctx)
    checked = row["provenance"]
    return {
        "rubric": checked["rubric_version_check"],
        "fixture": checked["fixture_version_check"],
        "comparison": row["comparison_status"],
    }


def test_both_versions_recorded_and_matching_make_a_run_verified() -> None:
    assert provenance() == {"rubric": "match", "fixture": "match", "comparison": "verified"}


@pytest.mark.parametrize(
    ("given", "rubric", "fixture", "comparison"),
    [
        ({"rubric": None}, "absent_in_record", "match", "unverified_provenance"),
        ({"fixture": None}, "match", "absent_in_record", "unverified_provenance"),
        ({"historical": True, "fixture": None}, "absent_in_record", "absent_in_record", "unverified_provenance"),
        ({"rubric": "r2"}, "mismatch", "match", "provenance_mismatch"),
        ({"fixture": "g2"}, "match", "mismatch", "provenance_mismatch"),
    ],
)
def test_a_missing_or_wrong_version_is_never_verified(
    given: dict[str, Any], rubric: str, fixture: str, comparison: str
) -> None:
    assert provenance(**given) == {"rubric": rubric, "fixture": fixture, "comparison": comparison}


@pytest.mark.parametrize(
    ("given", "rubric"),
    [
        ({"rubric": "malformed rubric"}, "mismatch"),
        ({"rubric": ""}, "absent_in_record"),
        ({"rubric": None}, "absent_in_record"),
        ({"rubric": 0}, "mismatch"),
        ({"rubric": []}, "mismatch"),
        ({"historical": True}, "absent_in_record"),
    ],
)
def test_a_later_record_cannot_supply_or_replace_the_launch_rubric_version(given: dict[str, Any], rubric: str) -> None:
    result = provenance(finished_rubric="r1", **given)

    assert result["rubric"] == rubric and result["comparison"] != "verified"


@pytest.mark.parametrize("value", ["r 1", " r1", "r1 ", "r1\n", "-r1", "r/1", "x" * 65])
def test_a_malformed_launch_version_is_never_verified_even_if_the_keys_hold_the_same_text(value: str) -> None:
    result = provenance(rubric=value, key_rubric=value)

    assert (result["rubric"], result["comparison"]) == ("mismatch", "provenance_mismatch")


@pytest.mark.parametrize("value", ["", " r1", "r 1", "r1\n", "-r1", "x" * 65])
def test_a_malformed_declared_version_is_refused(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        declared_version(value)


@pytest.mark.parametrize("module", ["run_eval", "retry_failed"])
def test_the_commands_refuse_a_malformed_rubric_version_before_doing_anything(module: str) -> None:
    command = __import__(f"evaluation.{module}", fromlist=["main"])

    with pytest.raises(SystemExit) as stopped:
        command.main(["--rubric-version", "no spaces", "--scenarios", "checkout-500s", "--from-records", "/nowhere"])

    assert stopped.value.code == 2
