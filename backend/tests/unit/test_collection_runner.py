# ruff: noqa: F811
"""The collection harness end to end, with fakes only: a fake simulator, a fake model, the real backend app
over its test client, and the real database. No live call, no real artifact, no answer key."""

import copy
import json
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from app.agent.provider import ProviderResponse
from app.config import get_settings
from app.db import get_db
from app.ingestion.locking import AdvisoryLock
from app.main import app
from app.models import EvaluationState, Incident, LogEntry, ToolCall
from app.rate_limit import limiter
from evaluation import collection
from evaluation.collection import GuardedHttp, Harness, run_attempt, run_sweep
from evaluation.intake import INTAKE
from evaluation.records import RecordWriter, read_records
from evaluation.selection import PlannedAttempt, select_attempts
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.fakes import FakeEvalSimulator
from tests.unit.test_evaluation_setup import evaluation_env, make_session, seeded  # noqa: F401
from tests.unit.test_orchestrator import GOOD_HYPOTHESIS, _make_tool_call_req

NOW = datetime(2026, 12, 20, 12, 7, 31, tzinfo=UTC)
STATUS_ARGS = {"service": "checkout-service"}


def planned(scenario_id: str, repeat: int = 1) -> PlannedAttempt:
    plan, _ = select_attempts([scenario_id], repeats=1)
    return PlannedAttempt(plan[0].scenario, repeat)


@dataclass
class HarnessSim(FakeEvalSimulator):
    """The fake simulator plus the two calls a generated scenario needs. Inject and tick change its state hash."""

    injected: list[str] = field(default_factory=list)
    ticked: list[int] = field(default_factory=list)
    lock_depth_at_mutation: list[bool] = field(default_factory=list)

    def eval_setup(self, **kwargs: Any) -> dict[str, Any]:
        response = super().eval_setup(**kwargs)
        if kwargs.get("fixture_id"):
            response.update(fixture_id=kwargs["fixture_id"], fixture_version="v-test")
        return response

    def inject_scenario(self, scenario_id: str) -> dict[str, Any]:
        self.injected.append(scenario_id)
        self.lock_depth_at_mutation.append(LOCK_HELD.is_set())
        self.current_hash = f"{self.current_hash[:-8]}{len(self.injected):08x}"
        return {"scenario_id": scenario_id, "injected_at": "t"}

    def eval_tick(self, count: int = 1, token: str | None = None) -> dict[str, Any]:
        self.ticked.append(count)
        self.lock_depth_at_mutation.append(LOCK_HELD.is_set())
        self.current_hash = f"{self.current_hash[:-8]}{len(self.ticked) + 0x1000:08x}"
        return {"ticks": count}


LOCK_HELD = threading.Event()
MAX_DEPTH = {"now": 0, "max": 0}


@pytest.fixture(autouse=True)
def _track_lock(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Counts how deep advisory-lock holding ever gets, so a nested take would show."""
    enter, exit_ = AdvisoryLock.__enter__, AdvisoryLock.__exit__
    MAX_DEPTH.update(now=0, max=0)

    def entered(self: AdvisoryLock) -> AdvisoryLock:
        result = enter(self)
        MAX_DEPTH["now"] += 1
        MAX_DEPTH["max"] = max(MAX_DEPTH["max"], MAX_DEPTH["now"])
        LOCK_HELD.set()
        return result

    def exited(self: AdvisoryLock, *info: object) -> None:
        MAX_DEPTH["now"] -= 1
        if MAX_DEPTH["now"] == 0:
            LOCK_HELD.clear()
        exit_(self, *info)

    monkeypatch.setattr(AdvisoryLock, "__enter__", entered)
    monkeypatch.setattr(AdvisoryLock, "__exit__", exited)
    yield


class Model:
    """A fake model: plays scripted responses, remembers every context it was handed."""

    def __init__(self, script: list[Any] | None = None) -> None:
        self.script = script or [tool_turn(), ProviderResponse(content=GOOD_HYPOTHESIS)]
        self.contexts: list[list[dict[str, Any]]] = []
        self.on_call: Callable[[int], None] | None = None
        self._turn = 0

    def __call__(self, messages: list[dict], schemas: list[dict], **_kw: Any) -> ProviderResponse:
        self.contexts.append(copy.deepcopy(messages))
        if len(messages) <= 2:  # system and user only: a new investigation starts the script again
            self._turn = 0
        self._turn += 1
        if self.on_call:
            self.on_call(self._turn)
        step = self.script[min(self._turn - 1, len(self.script) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step


def tool_turn(name: str = "get_service_status", args: dict | None = None) -> ProviderResponse:
    return ProviderResponse(content=None, tool_calls=[_make_tool_call_req(name, args or STATUS_ARGS)])


@pytest.fixture
def backend(
    evaluation_env: sa.Engine, seeded: Any, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient, None, None]:
    """The real app over committed sessions on the evaluation database."""

    opened: list[Session] = []

    def get_committed_db() -> Generator[Session, None, None]:
        session = Session(bind=evaluation_env)
        opened.append(session)
        try:
            yield session
        finally:
            session.close()

    limiter.reset()
    app.dependency_overrides[get_db] = get_committed_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()
    for session in opened:  # a stream the client stopped reading can leave its session to be closed late
        session.close()


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Model:
    fake = Model()
    monkeypatch.setattr("app.agent.orchestrator.call_llm", fake)
    return fake


class FakeClock:
    """Time that only moves when the harness sleeps, so waiting for a worker costs nothing."""

    def __init__(self) -> None:
        self.t = 0.0
        self.on_sleep: Callable[[], None] | None = None

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        if self.on_sleep:
            self.on_sleep()


@pytest.fixture
def env(evaluation_env: sa.Engine, backend: TestClient, tmp_path: Path) -> Harness:
    http = GuardedHttp(backend)
    http.login()
    clock = FakeClock()
    return Harness(
        engine=evaluation_env,
        sim=HarnessSim(),
        http=http,
        writer=RecordWriter(tmp_path, "sweep"),
        now=lambda: NOW,
        settle_seconds=0.0,
        termination_wait_seconds=1.0,
        sleep=clock.sleep,
        clock=clock.now,
    )


def finished(env: Harness) -> list[dict[str, Any]]:
    return [r for r in read_records(env.writer.path) if r["type"] == "attempt_finished"]


def incident_count(engine: sa.Engine) -> int:
    with Session(bind=engine) as db:
        return db.scalar(sa.select(sa.func.count()).select_from(Incident))


# ---------------------------------------------------------------------------
# The two ways of preparing a scenario, and what an attempt records
# ---------------------------------------------------------------------------


def test_a_generated_scenario_is_set_up_injected_ticked_ingested_and_investigated(env: Harness, model: Model) -> None:
    status, record = run_attempt(env, planned("checkout-500s"))

    assert status == "completed", record.get("traceback")
    sim = env.sim
    assert sim.injected == ["checkout-500s"] and sim.ticked == [collection.FAULT_TICKS]
    assert sim.setup_calls[0]["freeze_clock"] is True and "fixture_id" not in sim.setup_calls[0]
    setup = record["setup"]
    assert setup["prepared_hash"] != setup["baseline_hash"]  # captured after the attempt's own injection
    assert setup["fixture_id"] is None and setup["inject"]["scenario_id"] == "checkout-500s"
    assert record["before"]["snapshot_hash"] == record["after"]["snapshot_hash"] == setup["prepared_hash"]
    assert record["before"]["generation"] == record["after"]["generation"] == setup["generation"]


def test_a_fixture_scenario_is_loaded_by_id_and_never_ticked_or_injected(env: Harness, model: Model) -> None:
    status, record = run_attempt(env, planned("sx-n02"))

    assert status == "completed"
    assert env.sim.setup_calls[0]["fixture_id"] == "sx-n02"
    assert env.sim.injected == [] and env.sim.ticked == []
    assert record["setup"]["prepared_hash"] == record["setup"]["baseline_hash"]
    assert (record["setup"]["fixture_id"], record["setup"]["fixture_version"]) == ("sx-n02", "v-test")


def test_every_attempt_runs_a_verified_setup_and_a_fresh_incident_with_only_the_neutral_intake(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    for scenario_id in ("sx-n04", "checkout-500s", "sx-n04"):
        _, record = run_attempt(env, planned(scenario_id))
        title, description = INTAKE[scenario_id]
        assert (record["intake"]["title"], record["intake"]["description"]) == (title, description)

    assert len(env.sim.setup_calls) == 3  # one verified setup per attempt, none skipped
    assert incident_count(evaluation_env) == 3  # and a new incident each time
    ids = [r["intake"]["incident_id"] for r in finished(env)]
    assert len(set(ids)) == 3
    # nothing the model was sent names a scenario, its description or the manifest
    sent = json.dumps(model.contexts)
    assert "checkout-500s" not in sent and "sx-n04" not in sent and "Incident report" not in sent
    assert INTAKE["sx-n04"][0] in sent and INTAKE["checkout-500s"][0] in sent


def test_the_record_holds_everything_the_investigation_produced(env: Harness, model: Model) -> None:
    _, record = run_attempt(env, planned("sx-n07"))

    inv = record["investigation"]
    assert [c["outcome"] for c in inv["model_calls"]] == ["ok", "ok"] and inv["counted_model_calls"] == 2
    assert inv["hypotheses"][0]["confidence"] == "high" and inv["final_text"] == GOOD_HYPOTHESIS
    assert inv["confidence_stated"] is True
    assert inv["tool_calls"][0]["name"] == "get_service_status" and inv["tool_calls"][0]["output"]
    assert inv["evidence"] and inv["delivered_evidence_ids"] == [e["id"] for e in inv["evidence"]]
    assert inv["proposals"] == [] and inv["usage_totals"]["calls_with_exact_usage"] == 2
    sse = record["sse"]
    assert [e["type"] for e in sse["events"]] == ["tool_call", "hypothesis", "done"]
    assert sse["first_event_ms"] is not None and sse["total_ms"] is not None and sse["http_status"] == 200
    config = [r for r in read_records(env.writer.path) if r["type"] == "attempt_started"][0]["config"]
    assert config["model_call_ceiling"] == 25 and config["hidden_sdk_retries"] == 0 and config["provider"]


def test_the_context_recorded_is_exactly_what_the_model_was_handed(env: Harness, model: Model) -> None:
    _, record = run_attempt(env, planned("sx-n09"))

    recorded = [c["context_sent"]["messages"] for c in record["investigation"]["model_calls"]]
    assert recorded == model.contexts and len(recorded) == 2
    assert [m["role"] for m in recorded[1]][-1] == "tool"  # the tool result reached the second call


def test_a_missing_confidence_is_kept_as_missing_with_the_raw_text(env: Harness, model: Model) -> None:
    model.script = [ProviderResponse(content="HYPOTHESIS:\nSomething is slow.\n\nREASONING: a guess")]

    status, record = run_attempt(env, planned("sx-n02"))

    inv = record["investigation"]
    assert status == "completed"
    assert inv["confidence_stated"] is False and inv["hypotheses"][0]["confidence"] == "low"  # the default
    assert inv["final_text"] == model.script[0].content


# ---------------------------------------------------------------------------
# Failures stay failures
# ---------------------------------------------------------------------------


def test_a_failed_model_call_is_kept_as_a_failed_attempt_and_the_sweep_goes_on(env: Harness, model: Model) -> None:
    model.script = [tool_turn(), TimeoutError("provider timed out")]
    plan = [planned("sx-n02"), planned("sx-n04")]

    outcome = run_sweep(env, plan, manifest_version=1)

    first, second = finished(env)
    assert first["status"] == "investigation_failed" and first["investigation"]["hypotheses"] == []
    assert first["investigation"]["model_calls"][-1]["outcome"] == "api_error"
    assert first["investigation"]["counted_model_calls"] == 2
    assert [r["status"] for r in outcome["results"]] == ["investigation_failed", "investigation_failed"]
    assert second["scenario_id"] == "sx-n04" and outcome["stopped"] is None


def test_hitting_the_model_call_ceiling_is_a_failure_with_the_calls_counted(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    model.script = [tool_turn()]  # production limits: nothing is patched

    status, record = run_attempt(env, planned("sx-n02"))

    inv = record["investigation"]
    assert status == "investigation_failed" and len(model.contexts) == 25 and inv["counted_model_calls"] == 25
    assert inv["model_calls"][-1]["outcome"] == "ok" and inv["hypotheses"] == []
    assert any(e.get("kind") == "iteration_limit" for e in inv["errors"])
    # the last tool batch was never sent to the model, so its evidence was not delivered
    assert len(inv["evidence"]) == 25 and len(inv["delivered_evidence_ids"]) == 24


def test_an_sse_error_event_and_a_missing_done_are_recorded_as_failures(
    env: Harness, model: Model, backend: TestClient
) -> None:
    class Cut(GuardedHttp):
        pass

    real = env.http.stream_investigation

    def without_done(incident_id: str, *, timeout_seconds: float) -> collection.SseCapture:
        capture = real(incident_id, timeout_seconds=timeout_seconds)
        capture.events = [e for e in capture.events if e["type"] != "done"]
        return capture

    env.http.stream_investigation = without_done  # type: ignore[method-assign]
    status, record = run_attempt(env, planned("sx-n02"))

    assert status == "sse_failed" and "done" not in [e["type"] for e in record["sse"]["events"]]
    assert record["investigation"]["hypotheses"]  # what the backend did write is still kept


@pytest.mark.parametrize(
    ("raises", "expected"),
    [(httpx.ReadTimeout("slow"), "sse_timeout"), (httpx.ConnectError("refused"), "sse_failed")],
)
def test_a_stream_that_failed_before_any_evidence_of_a_result_stops_the_sweep(
    env: Harness, model: Model, backend: TestClient, monkeypatch: pytest.MonkeyPatch, raises: Exception, expected: str
) -> None:
    """No rows at all is not proof the worker is gone: it may only not have started yet."""
    original = backend.stream
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise raises
        return original(*args, **kwargs)

    monkeypatch.setattr(backend, "stream", flaky)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "termination_unverified" and len(outcome["results"]) == 1
    assert finished(env)[0]["termination"]["verified"] is False and len(env.sim.setup_calls) == 1


def test_the_backends_own_rejection_is_positive_evidence_that_nothing_ran(
    env: Harness, model: Model, backend: TestClient
) -> None:
    real = env.http.stream_investigation

    def rejected_then_normal(incident_id: str, *, timeout_seconds: float) -> collection.SseCapture:
        capture = collection.SseCapture(http_status=429)  # the rate limiter answered before any work
        env.http.stream_investigation = real  # type: ignore[method-assign]
        return capture

    env.http.stream_investigation = rejected_then_normal  # type: ignore[method-assign]

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    first = finished(env)[0]
    assert first["status"] == "sse_failed" and first["termination"] == {
        "verified": True, "rejected": True, "audit_rows": 0, "waited_ms": 0,
    }  # fmt: skip
    assert outcome["stopped"] is None and len(outcome["results"]) == 2


def test_a_server_error_is_not_a_rejection(env: Harness, model: Model) -> None:
    def broken(incident_id: str, *, timeout_seconds: float) -> collection.SseCapture:
        return collection.SseCapture(http_status=502)

    env.http.stream_investigation = broken  # type: ignore[method-assign]

    outcome = run_sweep(env, [planned("sx-n02")], manifest_version=1)

    assert outcome["stopped"] == "termination_unverified"


def test_a_failed_preparation_does_not_withdraw_a_newer_runs_readiness(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    receipt = collection.prepare_attempt(env, planned("sx-n02")).receipt
    with Session(bind=evaluation_env) as db:  # a newer run took over
        state = db.get(EvaluationState, 1)
        state.generation += 1
        db.commit()

    collection._invalidate(evaluation_env, "late failure of the older attempt", receipt)

    with Session(bind=evaluation_env) as db:
        assert db.get(EvaluationState, 1).ready is True


def test_a_failed_preparation_does_withdraw_its_own_readiness(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    receipt = collection.prepare_attempt(env, planned("sx-n02")).receipt

    collection._invalidate(evaluation_env, "this attempt's own failure", receipt)

    with Session(bind=evaluation_env) as db:
        assert db.get(EvaluationState, 1).ready is False


def test_a_harness_crash_is_recorded_with_its_cause_and_stops_the_sweep(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("collector bug")

    monkeypatch.setattr(collection, "collect_investigation", broken)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "crashed" and len(outcome["results"]) == 1
    record = finished(env)[0]
    assert record["status"] == "crashed" and "collector bug" in record["detail"] and "Traceback" in record["traceback"]
    assert read_records(env.writer.path)[-1]["type"] == "sweep_finished"


# ---------------------------------------------------------------------------
# Setup failures and drift stop the sweep
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "break_setup",
    [
        lambda sim: setattr(sim, "setup_error", RuntimeError("simulator down")),
        lambda sim: sim.status_overrides.update(ready=False),
        lambda sim: sim.response_overrides.update(generation=None),
        lambda sim: sim.response_overrides.update(snapshot_hash="nothex"),
    ],
)
def test_any_setup_failure_stops_the_sweep_before_an_investigation(
    env: Harness, model: Model, evaluation_env: sa.Engine, break_setup: Callable[[HarnessSim], None]
) -> None:
    break_setup(env.sim)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04"), planned("sx-n07")], manifest_version=1)

    assert outcome["stopped"] == "setup_failed" and len(outcome["results"]) == 1
    assert len(env.sim.setup_calls) == 1  # the next attempts never even asked for a setup
    assert model.contexts == [] and incident_count(evaluation_env) == 0
    record = finished(env)[0]
    assert record["status"] == "setup_failed" and "investigation" not in record
    with Session(bind=evaluation_env) as db:
        state = db.get(EvaluationState, 1)
        assert state is None or state.ready is False


def test_a_failed_injection_marks_the_state_not_ready_and_stops_the_sweep(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    def boom(self: HarnessSim, count: int = 1, token: str | None = None) -> dict:
        raise RuntimeError("tick failed")

    HarnessSim.eval_tick = boom  # type: ignore[method-assign]
    try:
        outcome = run_sweep(env, [planned("checkout-500s"), planned("sx-n02")], manifest_version=1)
    finally:
        del HarnessSim.eval_tick
        HarnessSim.eval_tick = _eval_tick_original  # type: ignore[method-assign]

    assert outcome["stopped"] == "setup_failed" and model.contexts == []
    with Session(bind=evaluation_env) as db:
        assert db.get(EvaluationState, 1).ready is False


_eval_tick_original = HarnessSim.eval_tick


def mutate_backend(engine: sa.Engine, what: str) -> None:
    with Session(bind=engine) as db:
        state = db.get(EvaluationState, 1)
        if what == "not_ready":
            state.ready = False
        elif what == "generation":
            state.generation += 1
        elif what == "run":
            import uuid

            state.run_id = uuid.uuid4()
        elif what == "baseline":
            state.baseline_hash = "0" * 64
        elif what == "counts":
            db.delete(db.scalars(sa.select(LogEntry)).first())
        db.commit()


DRIFTS = ["not_ready", "generation", "run", "baseline", "counts", "sim_hash", "sim_not_ready", "sim_generation"]


def apply_drift(env: Harness, what: str) -> None:
    if what.startswith("sim_"):
        sim = env.sim
        if what == "sim_hash":
            sim.current_hash = "f" * 64
        elif what == "sim_not_ready":
            sim.ready = False
        else:
            sim.generation += 1
    else:
        mutate_backend(env.engine, what)


@pytest.mark.parametrize("what", DRIFTS)
def test_drift_before_the_investigation_stops_everything(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    original = collection.prepare_attempt

    def prepare_then_drift(*args: Any, **kwargs: Any) -> Any:
        prepared = original(*args, **kwargs)
        apply_drift(env, what)
        return prepared

    monkeypatch.setattr(collection, "prepare_attempt", prepare_then_drift)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "drift" and len(outcome["results"]) == 1
    assert model.contexts == []  # no model call was spent on a state that was already wrong
    assert finished(env)[0]["status"] == "drift" and "before the investigation" in finished(env)[0]["detail"]


@pytest.mark.parametrize("what", DRIFTS)
def test_drift_during_the_investigation_is_caught_afterwards_and_the_record_is_kept(
    env: Harness, model: Model, what: str
) -> None:
    model.on_call = lambda n: apply_drift(env, what) if n == 2 else None

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    record = finished(env)[0]
    assert outcome["stopped"] == "drift" and len(outcome["results"]) == 1
    assert record["status"] == "drift" and "after the investigation" in record["detail"]
    # the failed attempt keeps what the investigation produced; it is flagged, not scored
    assert "before" in record and record["investigation"]["hypotheses"] and "after" not in record


# ---------------------------------------------------------------------------
# Never approve, never remediate, never disturb history
# ---------------------------------------------------------------------------


def test_a_proposal_stays_proposed_and_the_harness_decides_nothing(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    model.script = [
        tool_turn(),
        tool_turn("restart_service", {"service": "checkout-service", "reason": "looks stuck"}),
        ProviderResponse(content=GOOD_HYPOTHESIS),
    ]

    status, record = run_attempt(env, planned("sx-n02"))

    assert status == "completed"
    proposal = record["investigation"]["proposals"][0]
    assert proposal["name"] == "restart_service" and proposal["status"] == "proposed"
    assert proposal["decided_at"] is None and proposal["executed_at"] is None
    assert env.sim.reset_scenario_calls == []  # nothing was invoked on the simulator
    assert not any("/actions" in path or "/scenarios" in path for _, path in env.http.calls)
    with Session(bind=evaluation_env) as db:
        assert {t.status for t in db.scalars(sa.select(ToolCall)).all() if t.is_side_effecting} == {"proposed"}


def test_an_executed_side_effect_is_an_integrity_violation_that_stops_the_sweep(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = collection.collect_investigation

    def with_executed(engine: sa.Engine, incident_id: str) -> dict[str, Any]:
        collected = real(engine, incident_id)
        collected["tool_calls"].append({"name": "restart_service", "is_side_effecting": True, "status": "executed"})
        return collected

    monkeypatch.setattr(collection, "collect_investigation", with_executed)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "integrity_violation" and len(outcome["results"]) == 1
    assert finished(env)[0]["status"] == "integrity_violation"


def test_history_is_never_deleted_by_a_new_attempt(env: Harness, model: Model, evaluation_env: sa.Engine) -> None:
    _, first = run_attempt(env, planned("sx-n02"))
    run_attempt(env, planned("sx-n04"))

    with Session(bind=evaluation_env) as db:
        assert db.get(Incident, __import__("uuid").UUID(first["intake"]["incident_id"])) is not None
        assert db.scalar(sa.select(sa.func.count()).select_from(ToolCall)) == 2


def test_the_shared_lock_is_never_taken_twice_at_once_and_injection_happens_while_it_is_held(
    env: Harness, model: Model
) -> None:
    MAX_DEPTH.update(now=0, max=0)
    run_attempt(env, planned("checkout-500s"))
    run_attempt(env, planned("sx-n02"))

    assert MAX_DEPTH["max"] == 1
    assert env.sim.lock_depth_at_mutation == [True, True]  # inject and tick ran under the one lock


# ---------------------------------------------------------------------------
# Citations, records and reruns
# ---------------------------------------------------------------------------


def test_a_citation_to_evidence_the_model_never_received_is_flagged() -> None:
    collected = {
        "delivered_evidence_ids": ["e1", "e2"],
        "hypotheses": [{"citations": ["e1", "e9"]}, {"citations": ["e2", "e9", "e7"]}],
    }

    assert collection.undelivered_citations(collected) == ["e7", "e9"]
    assert (
        collection.undelivered_citations({"delivered_evidence_ids": ["e1"], "hypotheses": [{"citations": ["e1"]}]})
        == []
    )


def test_a_real_runs_citations_all_point_at_delivered_evidence(env: Harness, model: Model) -> None:
    _, record = run_attempt(env, planned("sx-n02"))

    assert record["undelivered_citations"] == []
    assert record["investigation"]["hypotheses"][0]["citations"]


def test_the_sweep_file_tells_a_complete_story_in_order(env: Harness, model: Model) -> None:
    run_sweep(env, [planned("sx-n02"), planned("checkout-500s")], manifest_version=1)

    types = [r["type"] for r in read_records(env.writer.path)]
    assert types == [
        "sweep_started",
        "attempt_started",
        "attempt_finished",
        "attempt_started",
        "attempt_finished",
        "sweep_finished",
    ]
    assert read_records(env.writer.path)[0]["plan"] == [
        {"scenario_id": "sx-n02", "repeat": 1},
        {"scenario_id": "checkout-500s", "repeat": 1},
    ]


def test_a_rerun_is_a_new_linked_attempt_in_a_new_file_and_the_failure_is_left_alone(
    env: Harness, model: Model, tmp_path: Path, evaluation_env: sa.Engine, backend: TestClient
) -> None:
    model.script = [TimeoutError("flaky")]
    run_sweep(env, [planned("sx-n02")], manifest_version=1)
    original = env.writer.path.read_bytes()
    failed = collection.failed_attempts(read_records(env.writer.path))
    assert [f["status"] for f in failed] == ["investigation_failed"]

    model.script = [tool_turn(), ProviderResponse(content=GOOD_HYPOTHESIS)]
    second = Harness(
        engine=evaluation_env,
        sim=env.sim,
        http=GuardedHttp(backend),
        writer=RecordWriter(tmp_path, "rerun"),
        now=lambda: NOW,
    )
    link = {"sweep_id": "sweep", "attempt_id": failed[0]["attempt_id"]}
    run_sweep(second, [planned("sx-n02")], manifest_version=1, rerun_of={0: link})

    assert env.writer.path.read_bytes() == original  # the failure was not replaced
    started = [r for r in read_records(second.writer.path) if r["type"] == "attempt_started"][0]
    assert started["rerun_of"] == link
    assert finished(second)[0]["status"] == "completed"
    assert collection.failed_attempts(read_records(second.writer.path)) == []


# ---------------------------------------------------------------------------
# Evaluation-only protection of the scenario list
# ---------------------------------------------------------------------------


def test_the_scenario_routes_do_not_exist_in_evaluation_mode(backend: TestClient) -> None:
    headers = {
        "Authorization": "Bearer "
        + backend.post("/api/auth/register", json={"email": "a@b.co", "password": "password123"}).json()["access_token"]
    }

    assert get_settings().evaluation_mode is True
    assert backend.get("/api/scenarios", headers=headers).status_code == 404
    assert backend.post("/api/scenarios/checkout-500s/inject", headers=headers).status_code == 404
    assert backend.post("/api/scenarios/checkout-500s/reset", headers=headers).status_code == 404


# ---------------------------------------------------------------------------
# Review round 1: termination, ordering inside the lock, kept records, usage, delivery, stream capture
# ---------------------------------------------------------------------------


def cut_stream(env: Harness, **changes: Any) -> None:
    """Runs the real stream, then reports it as having ended the way `changes` say."""
    real = env.http.stream_investigation

    def cut(incident_id: str, *, timeout_seconds: float) -> collection.SseCapture:
        capture = real(incident_id, timeout_seconds=timeout_seconds)
        for name, value in changes.items():
            setattr(capture, name, value)
        return capture

    env.http.stream_investigation = cut  # type: ignore[method-assign]


def test_a_cut_stream_whose_investigation_is_shown_to_have_stopped_lets_the_sweep_go_on(
    env: Harness, model: Model
) -> None:
    cut_stream(env, timed_out=True)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    first = finished(env)[0]
    assert first["status"] == "sse_timeout" and first["termination"]["verified"] is True
    assert outcome["stopped"] is None and len(outcome["results"]) == 2


def test_a_cut_stream_whose_worker_is_still_writing_stops_the_sweep_before_the_next_setup(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    env.settle_seconds = 1.0
    env.sleep.__self__.on_sleep = lambda: add_audit_row(evaluation_env)  # type: ignore[attr-defined]
    cut_stream(env, timed_out=True)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    record = finished(env)[0]
    assert outcome["stopped"] == "termination_unverified" and len(outcome["results"]) == 1
    assert record["status"] == "termination_unverified" and record["termination"]["verified"] is False
    assert record["investigation"]["found"] is True  # what was collected so far is kept
    assert len(env.sim.setup_calls) == 1  # the second attempt never prepared anything


def add_audit_row(engine: sa.Engine) -> None:
    from app.models import AuditLog

    with Session(bind=engine) as db:
        incident = db.scalars(sa.select(Incident).order_by(Incident.created_at.desc())).first()
        db.add(AuditLog(incident_id=incident.id, actor="system", action="tool_call", detail_json="{}"))
        db.commit()


def test_a_dropped_connection_with_no_result_is_not_trusted_without_a_terminal_row(
    env: Harness, model: Model, evaluation_env: sa.Engine
) -> None:
    def remove_terminal_rows() -> None:
        from app.models import AuditLog

        with Session(bind=evaluation_env) as db:
            db.execute(sa.delete(AuditLog).where(AuditLog.action.in_(collection.TERMINAL_ACTIONS)))
            db.commit()

    real = env.http.stream_investigation

    def drop(incident_id: str, *, timeout_seconds: float) -> collection.SseCapture:
        capture = real(incident_id, timeout_seconds=timeout_seconds)
        remove_terminal_rows()
        capture.transport_error = "RemoteProtocolError"
        return capture

    env.http.stream_investigation = drop  # type: ignore[method-assign]

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "termination_unverified" and len(env.sim.setup_calls) == 1


def test_a_superseded_run_is_refused_before_anything_is_injected_or_ticked(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tamper in (lambda: mutate_backend(env.engine, "generation"), lambda: setattr(env.sim, "generation", 99)):
        original = collection.run_evaluation_ingestion_cycle

        def superseded_first(
            *args: Any, _tamper: Callable[[], None] = tamper, _real: Any = original, **kwargs: Any
        ) -> Any:
            _tamper()
            return _real(*args, **kwargs)

        monkeypatch.setattr(collection, "run_evaluation_ingestion_cycle", superseded_first)
        env.sim.injected.clear()
        env.sim.ticked.clear()

        outcome = run_sweep(env, [planned("checkout-500s")], manifest_version=1)

        assert outcome["stopped"] == "setup_failed"
        assert env.sim.injected == [] and env.sim.ticked == []  # validated first, then nothing was changed
        monkeypatch.setattr(collection, "run_evaluation_ingestion_cycle", original)
        env.sim.generation = 1
        with Session(bind=env.engine) as db:  # leave the next round a clean slate
            db.execute(sa.delete(EvaluationState))
            db.commit()


@pytest.mark.parametrize("scenario_id", ["sx-n02", "checkout-500s"])
def test_the_checkpoint_is_taken_while_the_shared_lock_is_held(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch, scenario_id: str
) -> None:
    held: list[bool] = []
    original = collection._take_checkpoint

    def watched(*args: Any, **kwargs: Any) -> Any:
        held.append(LOCK_HELD.is_set())
        return original(*args, **kwargs)

    monkeypatch.setattr(collection, "_take_checkpoint", watched)

    status, _ = run_attempt(env, planned(scenario_id))

    assert held == [True] and status == "completed" and MAX_DEPTH["max"] == 1


def test_a_fixture_whose_state_moved_before_the_checkpoint_is_not_accepted_as_the_baseline(
    env: Harness, model: Model, monkeypatch: pytest.MonkeyPatch, evaluation_env: sa.Engine
) -> None:
    original = collection.prepare_evaluation_run

    def prepared_then_changed(*args: Any, **kwargs: Any) -> Any:
        receipt = original(*args, **kwargs)
        env.sim.current_hash = "e" * 64  # someone else touched the simulator after setup finished
        return receipt

    monkeypatch.setattr(collection, "prepare_evaluation_run", prepared_then_changed)

    outcome = run_sweep(env, [planned("sx-n02"), planned("sx-n04")], manifest_version=1)

    assert outcome["stopped"] == "setup_failed" and model.contexts == []
    with Session(bind=evaluation_env) as db:
        assert db.get(EvaluationState, 1).ready is False


def test_a_counted_call_with_no_usage_makes_the_total_unknown_and_keeps_a_lower_bound(
    env: Harness, model: Model
) -> None:
    model.script = [tool_turn(), TimeoutError("provider timed out")]

    _, record = run_attempt(env, planned("sx-n02"))

    totals = record["investigation"]["usage_totals"]
    assert totals["counted_calls"] == 2 and totals["calls_without_usage"] == [2] and totals["complete"] is False
    assert totals["prompt_tokens"] is None and totals["prompt_tokens_lower_bound"] is not None


def test_usage_reported_only_as_a_lower_bound_is_never_called_exact() -> None:
    rows = {
        1: {"prompt_tokens": 100, "completion_tokens": 10, "usage_lower_bound": False, "model": "m"},
        2: {"prompt_tokens": 50, "completion_tokens": 5, "usage_lower_bound": True, "model": "m"},
    }

    totals = collection._usage_totals([1, 2], rows)

    assert totals["complete"] is False and totals["calls_with_lower_bound_usage"] == [2]
    assert totals["prompt_tokens"] is None and totals["prompt_tokens_lower_bound"] == 150
    exact = collection._usage_totals([1], rows)
    assert exact["complete"] is True and exact["prompt_tokens"] == 100 and exact["completion_tokens"] == 10
    assert collection._usage_totals([], {})["complete"] is False  # nothing counted is not "exactly nothing"


def test_evidence_before_a_request_that_was_never_sent_is_not_delivered(env: Harness, model: Model) -> None:
    from app.agent.provider import PreflightError

    model.script = [tool_turn(), PreflightError("history cannot be translated")]

    status, record = run_attempt(env, planned("sx-n02"))

    inv = record["investigation"]
    assert status == "investigation_failed" and len(inv["evidence"]) == 1
    assert inv["model_calls"][-1]["outcome"] == "preflight_error" and inv["model_calls"][-1]["context_sent"]
    assert inv["delivered_evidence_ids"] == []  # a request was recorded, but it never left
    assert inv["counted_model_calls"] == 1


def test_a_malformed_frame_means_the_stream_capture_is_incomplete(env: Harness, model: Model) -> None:
    cut_stream(env, parse_errors=1)

    status, record = run_attempt(env, planned("sx-n02"))

    assert status == "sse_failed" and record["sse"]["parse_errors"] == 1
    assert record["investigation"]["hypotheses"]  # kept, but not reported as a clean completion


# --- retry provenance, through the real Claude adapter and SDK (TASKS.md item 15) --------------------------------


def claude_over(monkeypatch: pytest.MonkeyPatch, status: int) -> list[str]:
    """The real adapter and SDK over a transport that always answers `status`. Returns the requests sent."""
    import anthropic
    import httpx2  # the transport library this SDK version is built on

    sent: list[str] = []

    def answer(request: Any) -> Any:
        sent.append(request.url.path)
        body = {
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": GOOD_HYPOTHESIS}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(status, json=body if status == 200 else {"error": {"type": "x", "message": "x"}})

    real = anthropic.Anthropic

    def client(**kwargs: Any) -> Any:
        return real(**{**kwargs, "api_key": "test"}, http_client=httpx2.Client(transport=httpx2.MockTransport(answer)))

    monkeypatch.setattr(anthropic, "Anthropic", client)
    monkeypatch.setattr(get_settings(), "llm_provider", "anthropic")
    return sent


@pytest.mark.parametrize("status", [200, 429, 500])
def test_a_real_claude_call_is_sent_once_and_recorded_with_its_retry_setting(
    env: Harness, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    from evaluator import score_records

    sent = claude_over(monkeypatch, status)

    run_attempt(env, planned("checkout-500s"))

    investigation = finished(env)[0]["investigation"]
    assert len(sent) == 1
    (only,) = investigation["model_calls"]
    assert only["provenance"]["client"] == {
        "provider": "anthropic",
        "sdk": "anthropic",
        "sdk_version": "2.23.0",
        "max_retries": 0,
    }
    assert only["provenance"]["retry"] == {"classification": "not_retry", "of": None}
    assert investigation["retry_provenance"] == {"version": 1, "coverage": "complete"}
    assert score_records.retry_accounting(investigation)[:2] == (0, "established")


def gemini_over(monkeypatch: pytest.MonkeyPatch, status: int | None) -> list[str]:
    """The real adapter and SDK, with the stock transport answering `status`, or failing to connect when it
    is None. Returns the requests sent."""
    import httpx
    from google import genai

    sent: list[str] = []

    def answer(_transport: Any, request: Any) -> Any:
        sent.append(request.url.path)
        if status is None:
            raise httpx.ConnectError("refused", request=request)
        part = {"text": GOOD_HYPOTHESIS}
        body = {
            "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
        }
        headers = {"location": "https://example.invalid/elsewhere"} if status == 307 else {}
        error = {"error": {"code": status, "message": "x"}}
        return httpx.Response(status, headers=headers, json=body if status == 200 else error)

    real = genai.Client

    def client(**kwargs: Any) -> Any:
        return real(api_key="test", http_options=kwargs["http_options"])

    # Patched on the class, so the client keeps its own real transport and only the network is replaced.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    monkeypatch.setattr(genai, "Client", client)
    monkeypatch.setattr(get_settings(), "llm_provider", "gemini")
    return sent


@pytest.mark.parametrize("status", [200, 307, 429, 500, None])
def test_a_real_gemini_call_is_sent_once_and_recorded_with_its_retry_setting(
    env: Harness, monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    from evaluator import score_records

    sent = gemini_over(monkeypatch, status)

    run_attempt(env, planned("checkout-500s"))

    investigation = finished(env)[0]["investigation"]
    assert len(sent) == 1
    (only,) = investigation["model_calls"]
    assert only["counted"] is True and only["outcome"] == ("ok" if status == 200 else "api_error")
    assert only["provenance"]["client"] == {
        "provider": "gemini",
        "sdk": "google-genai",
        "sdk_version": "2.29.0",
        "max_retries": 0,
    }
    assert score_records.retry_accounting(investigation)[:2] == (0, "established")


def test_the_gemini_retry_setting_is_read_from_the_client_that_sends() -> None:
    import httpx
    from app.agent.provider import _gemini_retry_limit
    from google import genai
    from google.genai import types

    def built(attempts: int = 1, **client_args: Any) -> Any:
        options = types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=attempts),
            client_args={"follow_redirects": False, **client_args},
        )
        return genai.Client(api_key="test", http_options=options)

    assert _gemini_retry_limit(built()) == 0
    assert _gemini_retry_limit(built(3)) == 2
    # Anything below the SDK's own policy that could resend means no number is claimed.
    assert _gemini_retry_limit(built(follow_redirects=True)) is None
    assert _gemini_retry_limit(built(transport=httpx.HTTPTransport(retries=2))) is None
    assert _gemini_retry_limit(built(mounts={"all://": httpx.HTTPTransport(retries=1)})) is None
    assert _gemini_retry_limit(built(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))) is None
    assert _gemini_retry_limit(object()) is None  # nothing to read, so nothing is claimed


def test_a_gemini_request_that_cannot_be_prepared_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent import provider
    from google import genai

    def refuse(**_kwargs: Any) -> Any:
        raise ValueError("no key")

    monkeypatch.setattr(genai, "Client", refuse)
    provider.reset_client_evidence()

    with pytest.raises(provider.PreflightError):
        provider.call_gemini([{"role": "user", "content": "x"}], [])
    assert provider.client_evidence() is None


def test_a_fake_model_leaves_retries_unknown(env: Harness, model: Model) -> None:
    from evaluator import score_records

    run_attempt(env, planned("checkout-500s"))

    investigation = finished(env)[0]["investigation"]
    identities = [c["provenance"]["invocation_id"] for c in investigation["model_calls"]]
    assert len(set(identities)) == len(identities) == 2
    assert score_records.retry_accounting(investigation)[:2] == (None, "unsupported")


def test_a_preflight_failure_is_covered_and_is_not_a_retry(env: Harness, model: Model) -> None:
    from app.agent.provider import PreflightError
    from evaluator import score_records

    model.script = [PreflightError("no key")]

    run_attempt(env, planned("checkout-500s"))

    investigation = finished(env)[0]["investigation"]
    (only,) = investigation["model_calls"]
    assert only["counted"] is False and only["provenance"]["client"] is None
    assert score_records.retry_accounting(investigation)[:2] == (0, "established")


def test_a_call_with_no_outcome_row_makes_coverage_incomplete(env: Harness, model: Model) -> None:
    from app.models import AuditLog

    run_attempt(env, planned("checkout-500s"))
    incident_id = finished(env)[0]["intake"]["incident_id"]
    with Session(bind=env.engine) as db:
        rows = db.scalars(sa.select(AuditLog).where(AuditLog.action == "llm_attempt")).all()
        db.delete(rows[-1])
        db.commit()

    collected = collection.collect_investigation(env.engine, incident_id)

    assert collected["retry_provenance"]["coverage"] == "incomplete"


def test_the_transport_control_sees_every_send_when_retries_are_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without this, "sent once" could mean the transport cannot see a retry at all."""
    import anthropic

    sent = claude_over(monkeypatch, 500)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    with pytest.raises(anthropic.InternalServerError):
        anthropic.Anthropic(max_retries=2).messages.create(
            model="m", max_tokens=1, messages=[{"role": "user", "content": "x"}]
        )

    assert len(sent) == 3


def test_the_declared_rubric_version_and_the_simulators_versions_are_recorded(env: Harness, model: Model) -> None:
    env.sim.response_overrides = {"fixture_version": "g-test"}
    env.rubric_version = "r-test"

    run_attempt(env, planned("checkout-500s"))

    records = read_records(env.writer.path)
    started = next(r for r in records if r["type"] == "attempt_started")
    assert started["rubric_version"] == "r-test"
    assert finished(env)[0]["setup"]["fixture_version"] == "g-test"


def test_versions_the_runtime_cannot_establish_are_recorded_as_unknown(env: Harness, model: Model) -> None:
    run_attempt(env, planned("checkout-500s"))

    started = next(r for r in read_records(env.writer.path) if r["type"] == "attempt_started")
    assert started["rubric_version"] is None and finished(env)[0]["setup"]["fixture_version"] is None


@pytest.mark.parametrize("bad", ["", 3])
def test_a_generated_setup_with_an_unusable_version_is_refused(env: Harness, model: Model, bad: Any) -> None:
    env.sim.response_overrides = {"fixture_version": bad}

    with pytest.raises(collection.HarnessStop):
        run_attempt(env, planned("checkout-500s"))
