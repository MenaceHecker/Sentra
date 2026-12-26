"""Retry counts are a number only when the records establish them (TASKS.md item 15, decision D-4). Records here
are synthetic, including retry chains that no current scheduler produces."""

import copy
from pathlib import Path
from typing import Any

import pytest
from evaluator import score_records as sr

PINNED = {"provider": "anthropic", "sdk": "anthropic", "sdk_version": "2.23.0", "max_retries": 0}


def call(
    n: int,
    outcome: str = "ok",
    *,
    counted: bool = True,
    retry_of: int | None = None,
    scheduler: str = "fail_stop_loop",
    client: Any = "pinned",
) -> dict[str, Any]:
    if client == "pinned":
        client = dict(PINNED) if counted else None
    retry = {"classification": "not_retry", "of": None}
    if retry_of is not None:
        retry = {"classification": "retry", "of": f"{retry_of:032x}"}
    return {
        "attempt_no": n,
        "outcome": outcome,
        "counted": counted,
        "provenance": {
            "invocation_id": f"{n:032x}",
            "scheduler": scheduler,
            "scheduler_version": 1,
            "retry": retry,
            "client": client,
        },
    }


def investigation(*calls: dict[str, Any]) -> dict[str, Any]:
    return {"retry_provenance": {"version": 1, "coverage": "complete"}, "model_calls": list(calls)}


def chain(*calls: dict[str, Any]) -> dict[str, Any]:
    for c in calls:
        c["provenance"]["scheduler"] = "scheduler_links"
    return investigation(*calls)


def test_a_fail_stop_run_with_every_sent_call_covered_has_zero_retries() -> None:
    assert sr.retry_accounting(investigation(call(1), call(2)))[:2] == (0, "established")
    assert sr.retry_accounting(investigation(call(1, "api_error")))[:2] == (0, "established")
    assert sr.retry_accounting(investigation(call(1, "unusable")))[:2] == (0, "established")
    # Nothing was sent, so there is no client to show and nothing was retried.
    assert sr.retry_accounting(investigation(call(1, "preflight_error", counted=False)))[:2] == (0, "established")


def test_linked_retries_are_counted_and_whole_reruns_and_loop_calls_are_not() -> None:
    inv = chain(call(1, "api_error"), call(2, "unusable", retry_of=1), call(3, retry_of=2), call(4))
    assert sr.retry_accounting(inv)[:2] == (2, "established")


@pytest.mark.parametrize(
    ("inv", "status"),
    [
        (None, "absent"),
        ({"model_calls": [call(1)]}, "absent"),
        ({"retry_provenance": {"version": 2, "coverage": "complete"}, "model_calls": [call(1)]}, "unsupported"),
        ({"retry_provenance": {"version": True, "coverage": "complete"}, "model_calls": [call(1)]}, "unsupported"),
        ({"retry_provenance": {"version": 1, "coverage": "incomplete"}, "model_calls": [call(1)]}, "incomplete"),
        (investigation(call(1, client=None)), "unsupported"),
        (investigation(call(1, client={**PINNED, "max_retries": 2})), "unsupported"),
        (investigation(call(1, client={**PINNED, "max_retries": False})), "unsupported"),
        (investigation(call(1, client={**PINNED, "sdk_version": "9.9.9"})), "unsupported"),
        (investigation(call(1, client={**PINNED, "sdk_version": ["2.23.0"]})), "unsupported"),
        (investigation(call(1, client={**PINNED, "provider": "openai", "sdk": "openai"})), "unsupported"),
        (investigation(call(1, scheduler="other")), "unsupported"),
    ],
)
def test_unsupported_incomplete_and_legacy_provenance_stay_null(inv: Any, status: str) -> None:
    assert sr.retry_accounting(inv)[:2] == (None, status)


def broken(change: Any) -> dict[str, Any]:
    inv = chain(call(1, "api_error"), call(2, retry_of=1))
    change(inv["model_calls"])
    return inv


def set_retry(calls: list[dict[str, Any]], at: int, of: Any) -> None:
    calls[at]["provenance"]["retry"] = {"classification": "retry", "of": of}


@pytest.mark.parametrize(
    "inv",
    [
        broken(lambda c: set_retry(c, 1, f"{2:032x}")),  # itself
        broken(lambda c: set_retry(c, 0, f"{2:032x}")),  # forward
        broken(lambda c: set_retry(c, 1, f"{99:032x}")),  # another investigation's call
        broken(lambda c: set_retry(c, 1, None)),
        broken(lambda c: c[0].update(outcome="ok")),  # a successful call is never a target
        broken(lambda c: c[0].update(outcome="preflight_error", counted=False)),
        broken(lambda c: c[1].update(counted=False)),
        broken(lambda c: c[1]["provenance"].update(invocation_id=f"{1:032x}")),
        broken(lambda c: c[1]["provenance"].update(invocation_id="x")),
        broken(lambda c: c[1].pop("provenance")),
        broken(lambda c: c[1].update(attempt_no=0)),
        broken(lambda c: c[1].update(attempt_no=1)),  # repeated, so the order of the two calls is ambiguous
        investigation(call(1), {**call(2), "attempt_no": 1}),
        broken(lambda c: c[1]["provenance"].update(scheduler="fail_stop_loop")),
        investigation(call(1, "api_error"), call(2)),  # a fail-stop loop that did not stop
        investigation(call(1, "api_error"), call(2, retry_of=1)),
        {"retry_provenance": {"version": 1, "coverage": "complete"}, "model_calls": []},
        {"retry_provenance": "complete"},
    ],
)
def test_invalid_provenance_leaves_the_count_unknown(inv: dict[str, Any]) -> None:
    assert sr.retry_accounting(inv)[:2] == (None, "invalid")


@pytest.mark.parametrize("junk", [None, 1, "x", [], {}, [None], {"a": 1}])
def test_no_malformed_value_raises(junk: Any) -> None:
    base = chain(call(1, "api_error"), call(2, retry_of=1))
    for path in [
        ("retry_provenance",),
        ("retry_provenance", "version"),
        ("retry_provenance", "coverage"),
        ("model_calls",),
        ("model_calls", 1),
        ("model_calls", 1, "attempt_no"),
        ("model_calls", 1, "outcome"),
        ("model_calls", 1, "provenance"),
        ("model_calls", 1, "provenance", "retry"),
        ("model_calls", 1, "provenance", "retry", "of"),
        ("model_calls", 1, "provenance", "retry", "classification"),
        ("model_calls", 1, "provenance", "client"),
        ("model_calls", 1, "provenance", "client", "sdk"),
    ]:
        inv = copy.deepcopy(base)
        target: Any = inv
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = junk
        sr.retry_accounting(inv)


def test_the_supported_client_is_the_pinned_one() -> None:
    requirements = (Path(__file__).resolve().parents[2] / "requirements.txt").read_text()
    assert {(sdk, version) for _, sdk, version in sr.NO_HIDDEN_RETRY_CLIENTS} == {
        ("anthropic", "2.23.0"),
        ("google-genai", "2.29.0"),
    }
    for _, sdk, version in sr.NO_HIDDEN_RETRY_CLIENTS:
        assert f"{sdk}=={version}" in requirements


GEMINI = {"provider": "gemini", "sdk": "google-genai", "sdk_version": "2.29.0", "max_retries": 0}


@pytest.mark.parametrize("outcome", ["ok", "unusable", "api_error"])
def test_a_covered_gemini_call_is_established_whatever_its_outcome(outcome: str) -> None:
    assert sr.retry_accounting(investigation(call(1, outcome, client=GEMINI)))[:2] == (0, "established")


@pytest.mark.parametrize(
    "client",
    [
        None,
        {},
        "google-genai",
        {**GEMINI, "max_retries": None},
        {**GEMINI, "max_retries": 4},
        {**GEMINI, "max_retries": "0"},
        {**GEMINI, "sdk_version": "2.30.0"},
        {**GEMINI, "sdk_version": None},
        {**GEMINI, "sdk": "anthropic"},
        {**GEMINI, "provider": "anthropic"},
    ],
)
def test_missing_unsupported_or_malformed_gemini_evidence_stays_null(client: Any) -> None:
    assert sr.retry_accounting(investigation(call(1, "api_error", client=client)))[:2] == (None, "unsupported")
