# ruff: noqa: F811
"""Gemini free-tier pacing: the three limits, restarts and the daily reset, waits kept out of timings and
timeouts, admission, and 429s filed as quota failures. Fake clock and fake provider only."""

import json
import sys
import types
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agent import pacing, provider
from app.agent.orchestrator import ErrorEvent, HypothesisEvent, PacingEvent, run_investigation
from app.agent.provider import ProviderResponse, QuotaExhausted, QuotaRejected
from app.config import get_settings
from evaluation.collection import GuardedHttp, Harness, run_config, run_sweep
from evaluation.records import RecordError, read_records, unfinished_slots
from google import genai
from google.genai import errors
from sqlalchemy.orm import Session

from tests.unit.test_collection_runner import (  # noqa: F401
    Model,
    _track_lock,
    backend,
    env,
    evaluation_env,
    finished,
    make_session,
    model,
    planned,
    seeded,
)
from tests.unit.test_model_budget import audit, incident, scripted, tool_turn  # noqa: F401
from tests.unit.test_orchestrator import GOOD_HYPOTHESIS


class Clock:
    def __init__(self, start: datetime) -> None:
        self.time = start.timestamp()
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock(datetime(2026, 12, 27, 20, 0, tzinfo=UTC))  # noon in Los Angeles
    monkeypatch.setattr(pacing, "now", fake.now)
    monkeypatch.setattr(pacing, "sleep", fake.sleep)
    return fake


@pytest.fixture
def gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "llm_provider", "gemini")


def use(requests: int) -> None:
    pacing.ledger_path().write_text(json.dumps({"day": pacing._today(), "requests": requests, "recent": []}))


def test_a_request_past_the_per_minute_limit_waits_for_the_first_to_leave_the_window(clock: Clock) -> None:
    for _ in range(pacing.REQUESTS_PER_MINUTE):
        assert pacing.acquire(10)[1] == 0

    _, waited = pacing.acquire(10)

    assert waited == pytest.approx(pacing.WINDOW_SECONDS)
    assert pacing.remaining_today() == 500 - pacing.REQUESTS_PER_MINUTE - 1


def test_input_tokens_are_limited_per_minute_and_the_reported_count_replaces_the_estimate(clock: Clock) -> None:
    slot, _ = pacing.acquire(200_000)
    assert pacing.seconds_until_slot(60_000) == pytest.approx(pacing.WINDOW_SECONDS)

    pacing.settle(slot, 100_000)

    assert pacing.seconds_until_slot(60_000) == 0
    with pytest.raises(pacing.RequestTooLarge):
        pacing.acquire(250_001)


def test_the_day_is_capped_survives_a_restart_and_resets_at_midnight_pacific(clock: Clock) -> None:
    use(499)
    pacing.acquire(10)

    # Nothing is held in memory, so reading the file again is what a restarted process does.
    with pytest.raises(pacing.DailyLimitReached):
        pacing.acquire(10)
    clock.time = datetime(2026, 12, 28, 7, 59, tzinfo=UTC).timestamp()  # past UTC midnight, not Pacific
    assert pacing.remaining_today() == 0
    clock.time = datetime(2026, 12, 28, 8, 1, tzinfo=UTC).timestamp()
    assert pacing.remaining_today() == 500
    pacing.acquire(10)
    clock.time -= 86_400  # a clock set back does not hand the day out again
    assert pacing.remaining_today() == 499


def test_an_unreadable_ledger_sends_nothing(clock: Clock) -> None:
    pacing.ledger_path().write_text("not json")

    with pytest.raises(pacing.LedgerError):
        pacing.acquire(10)


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A fake google-genai client. Push an exception to raise; every send is appended to the list's copy."""
    script: list[Any] = []
    sent: list[int] = []

    class Client:
        def __init__(self, **_kw: Any) -> None:
            self.models = types.SimpleNamespace(generate_content=self.generate)

        def generate(self, **_kw: Any) -> Any:
            sent.append(1)
            raise script[0]

    monkeypatch.setattr(genai, "Client", Client)
    script.append(RuntimeError("boom"))
    script.append(sent)
    return script


def test_failed_requests_count_and_a_429_is_a_quota_failure_sent_once(clock: Clock, sdk: list[Any]) -> None:
    messages = [{"role": "user", "content": "hello"}]
    with pytest.raises(RuntimeError, match="boom"):
        provider.call_gemini(messages, [])
    sdk[0] = errors.ClientError(429, {"error": {"code": 429, "message": "slow down", "status": "X"}})

    with pytest.raises(QuotaRejected):
        provider.call_gemini(messages, [])

    assert len(sdk[1]) == 2 and pacing.remaining_today() == 498


def test_a_429_keeps_the_quota_it_named_and_nothing_else(clock: Clock, sdk: list[Any]) -> None:
    violation = {
        "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
        "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
        "quotaValue": "500",
        "quotaDimensions": {"model": "gemini-3.5-flash-lite", "project": "private-project"},
        "description": "private text",
    }
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "31s"},
        {"@type": "type.googleapis.com/google.rpc.Help", "violations": [violation], "retryDelay": "9s"},
    ]
    sdk[0] = errors.ClientError(429, {"error": {"code": 429, "message": "private text", "details": details}})

    with pytest.raises(QuotaRejected) as caught:
        provider.call_gemini([{"role": "user", "content": "hello"}], [])

    assert caught.value.quota == {
        "violations": [
            {
                "quota_id": violation["quotaId"],
                "quota_metric": violation["quotaMetric"],
                "quota_value": "500",
                "model": "gemini-3.5-flash-lite",
            }
        ],
        "retry_delay": "31s",
    }


@pytest.mark.parametrize(
    "body",
    [
        None,
        "text",
        {"error": "text"},
        {"error": {"details": "text"}},
        {"error": {"details": ["text", {"violations": "text", "retryDelay": "a b"}]}},
    ],
)
def test_an_unexpected_429_body_records_no_quota(body: Any) -> None:
    assert provider._quota_details(body) == {"violations": [], "retry_delay": None}


def test_the_command_refuses_to_resume_a_sweep_from_another_configuration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from evaluation import run_eval

    start = {"type": "sweep_started", "sweep_id": "one", "seq": 1, "config": {"harness_version": "7"}}
    start["plan"] = [{"scenario_id": "checkout-500s", "repeat": 1}]
    path = tmp_path / "sweep-one.jsonl"
    path.write_text(json.dumps(start) + "\n")

    assert run_eval.main(["--resume-from", str(path), "--records-dir", str(tmp_path)]) == 2
    assert "different configuration" in capsys.readouterr().out


@pytest.mark.parametrize("where", ["sweep_started", "attempt_started"])
def test_a_rerun_from_another_configuration_is_refused_before_collection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    from evaluation import retry_failed

    slot = {"scenario_id": "checkout-500s", "repeat": 1}
    records = [
        {"type": "sweep_started", "sweep_id": "one", "config": run_config(), "plan": [slot]},
        {"type": "attempt_started", "sweep_id": "one", "config": run_config(), "attempt_id": "a", **slot},
    ]
    next(r for r in records if r["type"] == where)["config"] = run_config() | {"harness_version": "7"}
    path = tmp_path / "sweep-one.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))

    args = ["--from-records", str(path), "--scenarios", "checkout-500s", "--records-dir", str(tmp_path)]
    assert retry_failed.main(args) == 2
    assert "different configuration" in capsys.readouterr().out
    assert list(tmp_path.glob("sweep-*.jsonl")) == [path]


@pytest.mark.parametrize(
    "value", ["AIzaSyD4-fake_Key0123456789", "projects/private-project", "private-project", "sk-ant-abc123"]
)
def test_an_identifier_shaped_value_in_the_wrong_format_is_dropped(value: str) -> None:
    violation = dict.fromkeys(("quotaId", "quotaMetric", "quotaValue"), value) | {"quotaDimensions": {"model": value}}
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": value},
    ]

    quota = provider._quota_details({"error": {"details": details}})

    assert quota["retry_delay"] is None and set(quota["violations"][0].values()) == {None}


def test_a_spent_day_is_refused_before_anything_is_sent(clock: Clock, sdk: list[Any]) -> None:
    use(500)

    with pytest.raises(QuotaExhausted):
        provider.call_gemini([{"role": "user", "content": "hello"}], [])

    assert sdk[1] == []


@pytest.mark.parametrize(("used", "starts"), [(475, True), (476, False)])
def test_an_investigation_starts_only_with_room_for_its_whole_ceiling(
    db_session: Session,
    incident: Any,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    gemini: None,
    used: int,
    starts: bool,
) -> None:
    calls = scripted(monkeypatch, [ProviderResponse(content=GOOD_HYPOTHESIS)])
    use(used)

    events = list(run_investigation(db_session, incident))

    assert bool(calls) is starts
    assert any(isinstance(e, HypothesisEvent if starts else ErrorEvent) for e in events)
    if not starts:
        assert audit(db_session, incident.id, "llm_error")[0]["kind"] == "quota_exhausted"


def test_a_wait_is_announced_recorded_and_left_out_of_the_call_time(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch, clock: Clock, gemini: None
) -> None:
    scripted(monkeypatch, [ProviderResponse(content=GOOD_HYPOTHESIS)])
    for _ in range(pacing.REQUESTS_PER_MINUTE):
        pacing.acquire(10)

    events = list(run_investigation(db_session, incident))

    (event,) = (e for e in events if isinstance(e, PacingEvent))
    assert event.wait_seconds == pytest.approx(61, abs=0.1) and clock.sleeps == [event.wait_seconds]
    (attempt,) = audit(db_session, incident.id, "llm_attempt")
    assert attempt["pacing_wait_ms"] == 61_000 and attempt["elapsed_ms"] < 5_000


def test_a_429_in_an_investigation_is_classified_as_quota(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch, gemini: None
) -> None:
    quota = {"violations": [{"quota_id": "PerMinute"}], "retry_delay": "31s"}
    calls = scripted(monkeypatch, [QuotaRejected("429", quota)])

    list(run_investigation(db_session, incident))

    (attempt,) = audit(db_session, incident.id, "llm_attempt")
    assert (attempt["counted"], attempt["outcome"], attempt["error_kind"]) == (True, "api_error", "quota")
    (error,) = audit(db_session, incident.id, "llm_error")
    assert (error["kind"], error["quota"], len(calls)) == ("quota", quota, 1)


def test_announced_waits_are_outside_the_stream_timeout_and_its_timings() -> None:
    elapsed = [0.0]

    def frames() -> Generator[bytes, None, None]:
        yield b'event: pacing\ndata: {"wait_seconds": 60}\n\n'
        elapsed[0] = 62.0
        yield b"event: hypothesis\ndata: {}\n\n"
        yield b"event: done\ndata: {}\n\n"

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=frames()))
    http = GuardedHttp(httpx.Client(transport=transport, base_url="http://x"), clock=lambda: elapsed[0])

    capture = http.stream_investigation("0" * 32, timeout_seconds=5)

    assert not capture.timed_out
    assert capture.pacing_wait_ms == 60_000 and capture.total_ms == 2_000
    assert capture.first_event_ms == 2_000 and capture.events[-1]["t_ms"] == 2_000


def test_a_quota_failure_stops_the_sweep_and_is_not_an_agent_failure(env: Harness, model: Model) -> None:
    model.script = [QuotaRejected("429")]

    outcome = run_sweep(env, [planned("checkout-500s"), planned("sx-n02")], manifest_version=1)

    assert outcome["stopped"] == "quota_failed" and len(model.contexts) == 1
    assert finished(env)[0]["status"] == "quota_failed"
    slots = unfinished_slots(read_records(env.writer.path))
    assert [(s, r, bool(link)) for s, r, link in slots] == [("checkout-500s", 1, True), ("sx-n02", 1, False)]


def test_no_attempt_is_set_up_without_quota_and_the_slots_are_left_to_resume(env: Harness, model: Model) -> None:
    env.quota_room = lambda: False

    outcome = run_sweep(env, [planned("checkout-500s")], manifest_version=1)

    records = read_records(env.writer.path)
    assert outcome["stopped"] == "quota_exhausted" and model.contexts == []
    assert [r["type"] for r in records] == ["sweep_started", "sweep_finished"]
    assert unfinished_slots(records) == [("checkout-500s", 1, None)]


def test_finished_attempts_are_not_run_again_whatever_their_result() -> None:
    plan = [{"scenario_id": name, "repeat": 1} for name in ("a", "b", "c")]
    records = [{"type": "sweep_started", "sweep_id": "s", "plan": plan}]
    for attempt_id, name, status in (("1", "a", "completed"), ("2", "b", "investigation_failed")):
        records.append({"type": "attempt_started", "attempt_id": attempt_id, "scenario_id": name, "repeat": 1})
        records.append({"type": "attempt_finished", "attempt_id": attempt_id, "status": status})

    assert unfinished_slots(records) == [("c", 1, None)]
    with pytest.raises(RecordError):
        unfinished_slots([])


@pytest.mark.parametrize("phase", ["1", "4"])
def test_resuming_refuses_held_back_work_before_the_backend_is_loaded(
    phase: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from evaluation import run_eval

    path = tmp_path / "sweep.jsonl"
    plan = [{"scenario_id": "sx-n01", "repeat": 1}]
    path.write_text(json.dumps({"type": "sweep_started", "sweep_id": "s", "plan": plan}) + "\n")
    monkeypatch.setitem(sys.modules, "app.db", None)

    assert run_eval.main(["--resume-from", str(path), "--phase", phase]) == 2
    assert capsys.readouterr().out.startswith("REFUSED: ")


def test_requests_still_in_flight_cannot_add_up_past_the_token_limit(clock: Clock) -> None:
    # Dense text: the estimate must not assume several bytes to a token.
    messages = [{"role": "user", "content": "7" * 130_000}]
    estimate = pacing.estimate_tokens(messages, [])
    assert estimate > 130_000
    pacing.acquire(estimate)

    assert pacing.seconds_until_slot(estimate) == pytest.approx(pacing.WINDOW_SECONDS)


def test_a_sweep_that_was_already_resumed_cannot_be_resumed_again(env: Harness, model: Model) -> None:
    from evaluation.records import resumed_by

    env.quota_room = lambda: False
    run_sweep(env, [planned("checkout-500s")], manifest_version=1, resumed_from="earlier")

    directory = env.writer.path.parent
    assert resumed_by({directory}, "earlier") == env.writer.sweep_id
    assert resumed_by({directory}, env.writer.sweep_id) is None


def test_the_command_refuses_a_second_resume_of_the_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from evaluation import run_eval

    plan = [{"scenario_id": "checkout-500s", "repeat": 1}]
    first = {"type": "sweep_started", "sweep_id": "one", "plan": plan, "config": run_config()}
    (tmp_path / "sweep-one.jsonl").write_text(json.dumps(first) + "\n")
    (tmp_path / "sweep-two.jsonl").write_text(json.dumps(first | {"sweep_id": "two", "resumed_from": "one"}) + "\n")

    code = run_eval.main(["--resume-from", str(tmp_path / "sweep-one.jsonl"), "--records-dir", str(tmp_path)])

    assert code == 2 and "already resumed by sweep-two.jsonl" in capsys.readouterr().out
    assert len(list(tmp_path.glob("sweep-*.jsonl"))) == 2
