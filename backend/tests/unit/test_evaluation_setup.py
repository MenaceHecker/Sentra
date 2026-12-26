"""Tests for the setup orchestration (app/ingestion/setup.py, session 4b.2).

Everything runs against the test database with committed sessions and a fake
simulator: no network, no real credential, no model calls.
"""

import asyncio
import dataclasses
import json
import threading
import uuid
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from app import main as app_main
from app.agent.orchestrator import ErrorEvent, run_investigation
from app.agent.provider import ProviderResponse, ToolCallRequest
from app.config import get_settings
from app.ingestion import setup as orchestration
from app.ingestion.evaluation import get_state, write_state
from app.ingestion.locking import AdvisoryLock
from app.ingestion.pipeline import run_ingestion_cycle
from app.ingestion.setup import (
    EvaluationConfigError,
    EvaluationSetupError,
    SetupReceipt,
    SetupRequest,
    prepare_evaluation_run,
)
from app.ingestion.sim_client import SimSystemClient, SimulatorSetupError
from app.models import (
    AuditLog,
    Deploy,
    EvaluationState,
    Evidence,
    Hypothesis,
    Incident,
    LogEntry,
    MetricPoint,
    RunbookChunk,
    RunbookDocument,
    Service,
    ToolCall,
    User,
)
from sqlalchemy.orm import Session

from tests.fakes import EVAL_SERVICES, FakeEvalSimulator, FakeSimSystemClient
from tests.unit.test_evaluation_state import _count, _lock_is_free

REF = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
TICKS = 4
DEPLOYS = 3
SessionFactory = Callable[[], Session]


@pytest.fixture
def make_session(engine: sa.Engine) -> Generator[SessionFactory, None, None]:
    """Independent committed sessions on the test engine. Leaves the tables empty afterwards."""
    opened: list[Session] = []

    def factory() -> Session:
        session = Session(bind=engine)
        opened.append(session)
        return session

    yield factory

    for session in opened:
        session.close()
    with Session(bind=engine) as cleaner:
        for table in (
            RunbookChunk,
            RunbookDocument,
            AuditLog,
            Evidence,
            Hypothesis,
            ToolCall,
            Incident,
            User,
            LogEntry,
            MetricPoint,
            Deploy,
            EvaluationState,
            Service,
        ):
            cleaner.execute(sa.delete(table))
        cleaner.commit()


@pytest.fixture
def seeded(make_session: SessionFactory) -> SessionFactory:
    from app.seed import seed_services

    with make_session() as db:
        seed_services(db)
    return make_session


def _request(seed: int = 1, **overrides: Any) -> SetupRequest:
    values: dict[str, Any] = {
        "seed": seed,
        "reference_time": REF,
        "baseline_ticks": TICKS,
        "tick_interval_seconds": 2.0,
        "deploys_per_service": DEPLOYS,
    }
    values.update(overrides)
    return SetupRequest(**values)


@pytest.fixture
def evaluation_env(engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> sa.Engine:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "evaluation_database_name", engine.url.database)
    monkeypatch.setattr(settings, "ingestion_lock_timeout_seconds", 10.0)
    return engine


def _state(session_factory: SessionFactory) -> EvaluationState | None:
    with session_factory() as db:
        state = get_state(db)
        if state is not None:
            db.expunge(state)
        return state


def _telemetry_rows(session_factory: SessionFactory) -> dict[str, set[tuple]]:
    """Everything an investigator could see, normalised so two setups with the same seed compare equal."""

    def offset(ts: datetime) -> int:
        return round((ts - REF) / timedelta(milliseconds=1))

    with session_factory() as db:
        names = {sid: name for sid, name in db.execute(sa.select(Service.id, Service.name))}
        return {
            "logs": {
                (names[r.service_id], r.level, r.message, offset(r.timestamp), r.trace_id)
                for r in db.scalars(sa.select(LogEntry))
            },
            "metrics": {
                (names[r.service_id], r.metric_name, r.value, offset(r.timestamp))
                for r in db.scalars(sa.select(MetricPoint))
            },
            "deploys": {
                (names[r.service_id], r.sha, r.message, offset(r.deployed_at)) for r in db.scalars(sa.select(Deploy))
            },
        }


def _telemetry_total(session_factory: SessionFactory) -> int:
    with session_factory() as db:
        return _count(db, LogEntry) + _count(db, MetricPoint) + _count(db, Deploy)


# ---------------------------------------------------------------------------
# Configuration and the dedicated database
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["mode_off", "no_dedicated_name", "wrong_database", "naive_time", "no_ticks", "bad_interval", "bad_deploys"]
)
def test_setup_refuses_unsafe_configuration_before_touching_anything(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    settings = get_settings()
    request = _request()
    if case == "mode_off":
        monkeypatch.setattr(settings, "evaluation_mode", False)
    elif case == "no_dedicated_name":
        monkeypatch.setattr(settings, "evaluation_database_name", "")
    elif case == "wrong_database":
        monkeypatch.setattr(settings, "evaluation_database_name", "some_other_database")
    elif case == "naive_time":
        request = _request(reference_time=datetime(2026, 12, 20, 12, 0, 0))
    elif case == "no_ticks":
        request = _request(baseline_ticks=0)
    elif case == "bad_interval":
        request = _request(tick_interval_seconds=0)
    elif case == "bad_deploys":
        request = _request(deploys_per_service=-1)
    simulator = FakeEvalSimulator()

    with pytest.raises(EvaluationConfigError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, request)

    assert caught.value.stage == "config"
    assert simulator.setup_calls == []
    assert _state(seeded) is None
    assert _lock_is_free(evaluation_env)


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


def test_setup_returns_a_detached_receipt_and_leaves_a_ready_baseline(
    evaluation_env: sa.Engine, seeded: SessionFactory
) -> None:
    simulator = FakeEvalSimulator()
    request = _request(seed=1)

    receipt = prepare_evaluation_run(evaluation_env, simulator, request)

    assert isinstance(receipt, SetupReceipt)
    assert (receipt.run_id, receipt.generation, receipt.seed) == (request.run_id, 1, 1)
    assert receipt.reference_time == REF
    assert receipt.baseline_hash == simulator.current_hash
    assert (receipt.baseline_ticks, receipt.tick_interval_seconds, receipt.deploys_per_service) == (TICKS, 2.0, DEPLOYS)
    assert {c.service for c in receipt.counts} == set(EVAL_SERVICES)
    assert all(c.metrics == 3 * TICKS and c.deploys == DEPLOYS for c in receipt.counts)

    # Detached: frozen, and nothing in it is a session or an ORM object.
    with pytest.raises(dataclasses.FrozenInstanceError):
        receipt.generation = 2  # type: ignore[misc]
    for value in dataclasses.asdict(receipt).values():
        assert isinstance(value, uuid.UUID | int | str | float | datetime | list | tuple)

    # The simulator was told to freeze its clock, once.
    assert len(simulator.setup_calls) == 1
    assert simulator.setup_calls[0]["freeze_clock"] is True

    # Durable and visible from a fresh session, and the baseline is what the counts say.
    state = _state(seeded)
    assert (state.run_id, state.generation, state.baseline_hash, state.ready) == (
        request.run_id,
        1,
        simulator.current_hash,
        True,
    )
    assert state.reference_time == REF
    with seeded() as db:
        from app.ingestion.evaluation import telemetry_counts

        counts = telemetry_counts(db)
    for entry in receipt.counts:
        assert counts[entry.service] == {"logs": entry.logs, "metrics": entry.metrics, "deploys": entry.deploys}
    assert _lock_is_free(evaluation_env)


def test_state_is_never_ready_while_the_baseline_is_being_built(
    evaluation_env: sa.Engine, seeded: SessionFactory
) -> None:
    """Invalidation is committed before the simulator is touched, and the state is not
    marked ready to make ingestion work: it stays not ready until the very end."""
    observed: dict[str, Any] = {}
    simulator = FakeEvalSimulator()
    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))  # an earlier, ready run

    def at_setup(_kwargs: dict[str, Any]) -> None:
        state = _state(seeded)
        observed["ready_at_simulator_call"] = state.ready
        observed["reason"] = state.invalidated_reason

    def at_fetch(_service: str) -> None:
        state = _state(seeded)
        observed.setdefault("ready_at_fetch", []).append(state.ready)
        observed.setdefault("telemetry_at_fetch", []).append(_telemetry_total(seeded))

    simulator.on_setup = at_setup
    simulator.on_get_logs = at_fetch
    prepare_evaluation_run(evaluation_env, simulator, _request(seed=2))

    assert observed["ready_at_simulator_call"] is False
    assert "starting" in observed["reason"]
    assert set(observed["ready_at_fetch"]) == {False}
    assert observed["telemetry_at_fetch"][0] == 0  # the old batch was already deleted
    assert _state(seeded).ready is True


# ---------------------------------------------------------------------------
# Every failure stage: no receipt, not ready, lock released
# ---------------------------------------------------------------------------


def _fail_stage(case: str, simulator: FakeEvalSimulator, monkeypatch: pytest.MonkeyPatch) -> tuple[str, bool]:
    """Arranges one failure. Returns (expected stage, whether the old telemetry should survive)."""
    drop = FakeEvalSimulator.DROP
    if case == "simulator_setup":
        simulator.setup_error = SimulatorSetupError("simulator setup returned HTTP 503, expected exactly 200")
        return "simulator_setup", True
    if case.startswith("receipt:"):
        field = case.split(":", 1)[1]
        overrides: dict[str, Any] = {
            "not_ready": {"ready": False},
            "no_generation": {"generation": drop},
            "zero_generation": {"generation": 0},
            "bool_generation": {"generation": True},
            "no_hash": {"snapshot_hash": drop},
            "short_hash": {"snapshot_hash": "abc"},
            "upper_hash": {"snapshot_hash": "A" * 64},
            "wrong_reference": {"reference_time": (REF + timedelta(seconds=1)).isoformat()},
            "no_reference": {"reference_time": drop},
            "wrong_seed": {"seed": 999},
            "wrong_ticks": {"baseline_ticks": TICKS + 1},
            "wrong_interval": {"tick_interval_seconds": 3.0},
            "not_frozen": {"freeze_clock": False},
            "missing_service": {
                "services": {"checkout-service": {"logs": 1, "metrics": 3 * TICKS, "deploys": DEPLOYS}}
            },
            "extra_service": {
                "services": {
                    **{n: {"logs": 1, "metrics": 3 * TICKS, "deploys": DEPLOYS} for n in EVAL_SERVICES},
                    "billing-service": {"logs": 1, "metrics": 3 * TICKS, "deploys": DEPLOYS},
                }
            },
            "negative_count": {
                "services": {n: {"logs": -1, "metrics": 3 * TICKS, "deploys": DEPLOYS} for n in EVAL_SERVICES}
            },
            "wrong_metric_count": {
                "services": {n: {"logs": 1, "metrics": 5, "deploys": DEPLOYS} for n in EVAL_SERVICES}
            },
            "wrong_deploy_count": {
                "services": {n: {"logs": 1, "metrics": 3 * TICKS, "deploys": 99} for n in EVAL_SERVICES}
            },
        }[field]
        simulator.response_overrides = overrides
        return "validate_receipt", True
    if case.startswith("status:"):
        field = case.split(":", 1)[1]
        simulator.status_overrides = {
            "not_ready": {"ready": False},
            "other_generation": {"generation": 50},
            "other_hash": {"snapshot_hash": "f" * 64},
            "no_hash": {"snapshot_hash": drop},
        }[field]
        return "validate_status", True
    if case == "cleanup":
        monkeypatch.setattr(orchestration, "delete_current_telemetry", _raise("cleanup blew up"))
        return "cleanup", True
    if case == "ingest_baseline":
        simulator.on_get_logs = _raise("simulator went away while fetching")
        return "ingest_baseline", False
    if case == "verify_counts":
        original = simulator.eval_setup

        def inflated(**kwargs: Any) -> dict[str, Any]:
            response = original(**kwargs)
            for entry in response["services"].values():
                entry["logs"] += 5  # claims more logs than the simulator will serve
            return response

        simulator.eval_setup = inflated  # type: ignore[method-assign]
        return "verify_counts", False
    if case == "verify_status":
        first_call = simulator.eval_status_calls  # calls made by the earlier good run don't count

        simulator.eval_status_hook = lambda call: {
            "ready": True,
            "generation": simulator.generation + (1 if call - first_call >= 2 else 0),
            "snapshot_hash": simulator.current_hash,
        }
        return "verify_status", False
    if case in ("publish", "publish_after_write"):
        real_write = orchestration.write_state

        def write_state_failing_for_ready(db: Session, **kwargs: Any) -> Any:
            if kwargs.get("ready"):
                if case == "publish_after_write":
                    real_write(db, **kwargs)  # the row is updated and locked, then the step fails
                raise RuntimeError("could not publish the ready state")
            return real_write(db, **kwargs)

        monkeypatch.setattr(orchestration, "write_state", write_state_failing_for_ready)
        return "publish", False
    raise AssertionError(case)


def _raise(message: str) -> Callable[..., Any]:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(message)

    return boom


FAILURE_CASES = [
    "simulator_setup",
    *(f"receipt:{name}" for name in (
        "not_ready", "no_generation", "zero_generation", "bool_generation", "no_hash", "short_hash", "upper_hash",
        "wrong_reference", "no_reference", "wrong_seed", "wrong_ticks", "wrong_interval", "not_frozen",
        "missing_service", "extra_service", "negative_count", "wrong_metric_count", "wrong_deploy_count",
    )),
    *(f"status:{name}" for name in ("not_ready", "other_generation", "other_hash", "no_hash")),
    "cleanup",
    "ingest_baseline",
    "verify_counts",
    "verify_status",
    "publish",
    "publish_after_write",
]  # fmt: skip


@pytest.mark.parametrize("case", FAILURE_CASES)
def test_every_failure_stage_returns_no_receipt_leaves_not_ready_and_frees_the_lock(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    simulator = FakeEvalSimulator()
    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))  # a good earlier run
    old_rows = _telemetry_rows(seeded)
    stage, old_telemetry_survives = _fail_stage(case, simulator, monkeypatch)
    request = _request(seed=2)
    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, request)

    assert caught.value.stage == stage, str(caught.value)

    state = _state(seeded)
    assert state is None or state.ready is False, "a failed setup must never leave the batch ready"
    if old_telemetry_survives:
        assert _telemetry_rows(seeded) == old_rows
    else:
        assert _telemetry_total(seeded) == 0  # cleanup was committed, the baseline rolled back
    assert _lock_is_free(evaluation_env)


def test_a_failure_before_any_change_leaves_the_previous_state_as_it_was(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented exception to 'always not ready': if invalidation itself cannot be
    written, nothing has changed yet, so the previous state is untouched. The caller
    relies on the exception, not on the stored state."""
    simulator = FakeEvalSimulator()
    first = _request(seed=1)
    prepare_evaluation_run(evaluation_env, simulator, first)
    monkeypatch.setattr(orchestration, "invalidate_readiness", _raise("cannot write"))

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, _request(seed=2))

    assert caught.value.stage == "invalidate"
    assert len(simulator.setup_calls) == 1  # the simulator was never asked again
    state = _state(seeded)
    assert state.ready is True and state.run_id == first.run_id
    assert _lock_is_free(evaluation_env)


def test_a_failure_after_the_simulator_moved_records_the_new_generation_as_not_ready(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulator = FakeEvalSimulator()
    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))
    _fail_stage("ingest_baseline", simulator, monkeypatch)
    request = _request(seed=2)

    with pytest.raises(EvaluationSetupError):
        prepare_evaluation_run(evaluation_env, simulator, request)

    state = _state(seeded)
    assert state.ready is False
    assert (state.run_id, state.generation, state.baseline_hash) == (request.run_id, 2, simulator.current_hash)
    assert "ingest_baseline" in state.invalidated_reason


def test_a_failed_publish_leaves_no_row_locks_and_no_baseline_rows(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulator = FakeEvalSimulator()
    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))
    _fail_stage("publish_after_write", simulator, monkeypatch)

    with pytest.raises(EvaluationSetupError):
        prepare_evaluation_run(evaluation_env, simulator, _request(seed=2))

    assert _telemetry_total(seeded) == 0
    with seeded() as other:
        other.execute(sa.select(EvaluationState).with_for_update(nowait=True))  # raises if a lock is left behind
        other.rollback()


def test_failing_to_write_the_not_ready_marker_does_not_hide_the_real_error(
    evaluation_env: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulator = FakeEvalSimulator(setup_error=SimulatorSetupError("simulator setup returned HTTP 500"))
    monkeypatch.setattr(orchestration, "invalidate_readiness", _raise("database went away"))

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, _request())

    assert caught.value.stage == "invalidate"
    assert "database went away" in str(caught.value)
    assert _lock_is_free(evaluation_env)


# ---------------------------------------------------------------------------
# Before the lock, and exact-200 handling end to end
# ---------------------------------------------------------------------------


def test_a_busy_lock_fails_before_anything_changes(evaluation_env: sa.Engine, seeded: SessionFactory) -> None:
    simulator = FakeEvalSimulator()
    first = _request(seed=1)
    prepare_evaluation_run(evaluation_env, simulator, first)
    rows = _telemetry_rows(seeded)
    get_settings().ingestion_lock_timeout_seconds = 0.2

    with AdvisoryLock(evaluation_env):
        with pytest.raises(EvaluationSetupError) as caught:
            prepare_evaluation_run(evaluation_env, simulator, _request(seed=2))

    assert caught.value.stage == "lock"
    assert len(simulator.setup_calls) == 1
    assert _telemetry_rows(seeded) == rows
    assert _state(seeded).ready is True and _state(seeded).run_id == first.run_id  # documented: unchanged


def test_an_unreachable_database_fails_before_the_simulator_is_asked(
    evaluation_env: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = sa.create_engine(
        "postgresql+psycopg://sentra:sentra@127.0.0.1:1/" + evaluation_env.url.database,
        connect_args={"connect_timeout": 1},
    )
    simulator = FakeEvalSimulator()
    try:
        with pytest.raises(EvaluationSetupError) as caught:
            prepare_evaluation_run(dead, simulator, _request())
    finally:
        dead.dispose()

    assert caught.value.stage == "lock"
    assert simulator.setup_calls == []


@pytest.mark.parametrize(
    ("status_code", "body"), [(201, {"ready": True}), (204, {}), (200, {"ready": False}), (503, {})]
)
def test_the_real_client_cannot_pass_anything_but_an_exact_200_ready_response(
    evaluation_env: sa.Engine, seeded: SessionFactory, status_code: int, body: dict[str, Any]
) -> None:
    import httpx

    client = SimSystemClient(base_url="http://simulator.test")
    client._client = httpx.Client(
        base_url="http://simulator.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(status_code, json=body)),
    )

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, client, _request())

    assert caught.value.stage == "simulator_setup"
    state = _state(seeded)
    assert state is None or state.ready is False
    assert _lock_is_free(evaluation_env)


# ---------------------------------------------------------------------------
# Strict types, and lock release failing after a successful publish
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "request_overrides"),
    [
        ({"seed": True}, {"seed": 1}),  # True == 1
        ({"baseline_ticks": float(TICKS)}, {}),  # 4.0 == 4
        ({"baseline_ticks": True}, {"baseline_ticks": 1}),
        ({"tick_interval_seconds": True}, {"tick_interval_seconds": 1}),
        ({"generation": 1.0}, {}),
        ({"generation": True}, {}),
        ({"services": {n: {"logs": 1.0, "metrics": 3 * TICKS, "deploys": DEPLOYS} for n in EVAL_SERVICES}}, {}),
    ],
)
def test_receipt_echoes_must_be_the_right_type_not_just_equal(
    evaluation_env: sa.Engine, seeded: SessionFactory, override: dict[str, Any], request_overrides: dict[str, Any]
) -> None:
    simulator = FakeEvalSimulator(response_overrides=override)

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, _request(**request_overrides))

    assert caught.value.stage == "validate_receipt"
    state = _state(seeded)
    assert state is None or state.ready is False


@pytest.mark.parametrize("generation", [True, 1.0, "1"])
def test_status_generation_must_be_a_real_integer_equal_to_the_receipt(
    evaluation_env: sa.Engine, seeded: SessionFactory, generation: Any
) -> None:
    simulator = FakeEvalSimulator(status_overrides={"generation": generation})  # the receipt says generation 1

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, _request())

    assert caught.value.stage == "validate_status"


class _LockThatFailsToRelease(AdvisoryLock):
    """Releases for real, then reports a failure, as a failed unlock would."""

    def __exit__(self, *exc_info: object) -> None:
        super().__exit__(*exc_info)
        raise RuntimeError("unlock failed")


def test_a_lock_release_failure_after_publishing_returns_no_receipt_and_marks_the_run_not_ready(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orchestration, "AdvisoryLock", _LockThatFailsToRelease)
    simulator = FakeEvalSimulator()
    request = _request(seed=1)

    with pytest.raises(EvaluationSetupError) as caught:
        prepare_evaluation_run(evaluation_env, simulator, request)

    assert caught.value.stage == "unlock"
    state = _state(seeded)
    assert state.ready is False  # it was published as ready, then withdrawn
    assert (state.run_id, state.generation) == (request.run_id, 1)
    assert "lock release failed" in state.invalidated_reason
    assert _telemetry_total(seeded) > 0  # the baseline is still there; setup just has to be run again
    assert _lock_is_free(evaluation_env)


class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt without stopping the test run."""


class _LockInterruptedOnRelease(AdvisoryLock):
    def __exit__(self, *exc_info: object) -> None:
        super().__exit__(*exc_info)
        raise _Interrupt


def test_an_interrupt_while_releasing_the_lock_after_publishing_still_withdraws_readiness(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orchestration, "AdvisoryLock", _LockInterruptedOnRelease)
    request = _request(seed=1)

    with pytest.raises(_Interrupt):  # the interrupt itself, not wrapped in a setup error
        prepare_evaluation_run(evaluation_env, FakeEvalSimulator(), request)

    state = _state(seeded)
    assert state.ready is False
    assert (state.run_id, state.generation) == (request.run_id, 1)
    assert "lock release failed" in state.invalidated_reason
    assert _lock_is_free(evaluation_env)


def test_withdrawing_readiness_after_a_release_failure_never_touches_another_runs_state(
    evaluation_env: sa.Engine, seeded: SessionFactory
) -> None:
    other = uuid.uuid4()
    with seeded() as db:
        write_state(db, run_id=other, generation=7, baseline_hash="h", reference_time=REF, ready=True)
        db.commit()

    orchestration._invalidate_if_current(evaluation_env, _request(), generation=7, reason="not yours")

    assert _state(seeded).ready is True  # another run's row: left alone
    mine = _request()
    with seeded() as db:
        write_state(db, run_id=mine.run_id, generation=8, baseline_hash="h", reference_time=REF, ready=True)
        db.commit()
    orchestration._invalidate_if_current(evaluation_env, mine, generation=7, reason="old generation")
    assert _state(seeded).ready is True  # right run, wrong generation: left alone
    orchestration._invalidate_if_current(evaluation_env, mine, generation=8, reason="mine")
    assert _state(seeded).ready is False


# ---------------------------------------------------------------------------
# A -> B -> A through the backend tools, with mocked investigations
# ---------------------------------------------------------------------------


def _investigate(
    seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch, label: str
) -> tuple[uuid.UUID, list[list[dict[str, Any]]]]:
    """One mocked investigation in its own session: read logs and deploys through the real
    tools, then give a hypothesis. No model is called. Returns the incident id and a copy of
    every message list the "model" was sent, so a test can look at what its context held."""
    steps = [
        ProviderResponse(
            content=None,
            tool_calls=[
                ToolCallRequest(
                    id=str(uuid.uuid4()),
                    name="query_logs",
                    arguments={"service": "checkout-service", "level": "ERROR", "limit": 50},
                ),
                ToolCallRequest(
                    id=str(uuid.uuid4()), name="get_recent_deploys", arguments={"service": "checkout-service"}
                ),
            ],
        ),
        ProviderResponse(
            content="HYPOTHESIS:\nA synthetic finding.\n\nCONFIDENCE: low\nREASONING: Mocked.", tool_calls=[]
        ),
    ]
    queue = list(steps)
    requests: list[list[dict[str, Any]]] = []

    def mocked_model(messages: list[dict[str, Any]], schemas: list[dict], **kw: Any) -> ProviderResponse:
        requests.append(json.loads(json.dumps(messages, default=str)))  # a snapshot, as the model would see it
        return queue.pop(0)

    monkeypatch.setattr("app.agent.orchestrator.call_llm", mocked_model)
    with seeded() as db:
        user = User(email=f"investigator+{uuid.uuid4()}@example.com", hashed_password="x")
        db.add(user)
        db.flush()
        incident = Incident(user_id=user.id, title=f"synthetic investigation {label}")
        db.add(incident)
        db.commit()
        events = list(run_investigation(db, incident))
        assert not [e for e in events if isinstance(e, ErrorEvent)]
        return incident.id, requests


def _without_ids(requests: list[list[dict[str, Any]]], label: str) -> str:
    """The messages as text, with run labels and generated ids set aside, for comparing two runs."""
    import re

    text = json.dumps(requests).replace(label, "X")
    return re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "ID", text)


def _tool_outputs(seeded: SessionFactory, incident_id: uuid.UUID) -> str:
    with seeded() as db:
        rows = db.scalars(sa.select(ToolCall).where(ToolCall.incident_id == incident_id).order_by(ToolCall.tool_name))
        return json.dumps([[r.tool_name, r.tool_input_json, r.tool_output_json, r.status] for r in rows])


def _history(seeded: SessionFactory, incident_id: uuid.UUID) -> dict[str, Any]:
    with seeded() as db:
        return {
            "tool_calls": _tool_outputs(seeded, incident_id),
            "evidence": sorted(
                (e.evidence_type, e.summary)
                for e in db.scalars(sa.select(Evidence).where(Evidence.incident_id == incident_id))
            ),
            "hypotheses": [
                h.summary for h in db.scalars(sa.select(Hypothesis).where(Hypothesis.incident_id == incident_id))
            ],
            "audit": sorted(
                (a.action, a.detail_json)
                for a in db.scalars(sa.select(AuditLog).where(AuditLog.incident_id == incident_id))
            ),
        }


def test_a_then_b_then_a_through_the_backend_has_no_stale_data_and_keeps_history(
    evaluation_env: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulator = FakeEvalSimulator()

    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))
    a_first = _telemetry_rows(seeded)
    incident_a1, a1_requests = _investigate(seeded, monkeypatch, "A1")
    a1_history = _history(seeded, incident_a1)
    assert "sig-1" in a1_history["tool_calls"] and "sig-2" not in a1_history["tool_calls"]

    prepare_evaluation_run(evaluation_env, simulator, _request(seed=2))
    b_rows = _telemetry_rows(seeded)
    flattened = json.dumps({k: sorted(map(str, v)) for k, v in b_rows.items()})
    assert "sig-1" not in flattened  # no log, metric or deploy of A survives
    assert "sig-2" in flattened
    assert _history(seeded, incident_a1) == a1_history  # A's investigation record is untouched

    incident_b, b_requests = _investigate(seeded, monkeypatch, "B")
    b_history = _history(seeded, incident_b)
    assert "sig-2" in b_history["tool_calls"] and "sig-1" not in b_history["tool_calls"]
    assert all("sig-1" not in text for _, text in b_history["evidence"])

    # What B's "model" was actually sent: only B's own incident and the evidence delivered to B.
    b_context = json.dumps(b_requests)
    assert "synthetic investigation B" in b_context and str(incident_b) not in json.dumps(a1_requests)
    assert "synthetic investigation A1" not in b_context and str(incident_a1) not in b_context
    assert "sig-1" not in b_context  # nothing of A's logs, deploys or evidence
    assert "sig-2" in b_context  # B's own delivered evidence is there
    assert [m["role"] for m in b_requests[0]] == ["system", "user"]  # a fresh conversation, no carried-over turns
    assert [m["role"] for m in b_requests[1]] == ["system", "user", "assistant", "tool", "tool"]
    assert sum(1 for m in b_requests[1] if m["role"] == "user") == 1

    prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))
    assert _telemetry_rows(seeded) == a_first  # the second A equals the first A
    incident_a2, a2_requests = _investigate(seeded, monkeypatch, "A2")
    a2_history = _history(seeded, incident_a2)
    assert a2_history["tool_calls"] == a1_history["tool_calls"]  # same tools, same inputs, same outputs
    a2_context = json.dumps(a2_requests)
    assert "synthetic investigation A2" in a2_context
    assert "synthetic investigation B" not in a2_context and "synthetic investigation A1" not in a2_context
    assert "sig-2" not in a2_context and "sig-1" in a2_context
    # Same evidence delivered as the first A once the run labels are set aside.
    assert _without_ids(a2_requests, "A2") == _without_ids(a1_requests, "A1")

    # All three investigations are still there, and the earlier two did not change.
    assert _history(seeded, incident_a1) == a1_history
    assert _history(seeded, incident_b) == b_history
    with seeded() as db:
        assert _count(db, Incident) == 3
        assert get_state(db).generation == 3


# ---------------------------------------------------------------------------
# Barriers: ingestion before and during setup
# ---------------------------------------------------------------------------


def test_ingestion_in_flight_before_setup_commits_first_and_is_then_cleaned_up(
    evaluation_env: sa.Engine, seeded: SessionFactory
) -> None:
    log = {"timestamp": REF.isoformat(), "level": "INFO", "message": "stale", "trace_id": "s"}
    deploy = {"sha": "stale01", "message": "stale", "deployed_at": REF.isoformat(), "deployed_by": "x"}
    stale = FakeSimSystemClient(
        logs_by_service={"checkout-service": [log]},
        deploys_by_service={"checkout-service": [deploy]},
    )
    fetched = threading.Event()
    release = threading.Event()
    seen_at_simulator_call: dict[str, int] = {}

    def hold(_service: str) -> None:
        fetched.set()
        assert release.wait(timeout=10)

    stale.on_get_logs = hold
    simulator = FakeEvalSimulator()

    def at_setup(_kwargs: dict[str, Any]) -> None:
        seen_at_simulator_call["rows"] = _telemetry_total(seeded)

    simulator.on_setup = at_setup
    outcome: dict[str, Any] = {}

    def ingest() -> None:
        with seeded() as db:
            run_ingestion_cycle(db, stale)

    def setup() -> None:
        outcome["receipt"] = prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))

    ingest_thread = threading.Thread(target=ingest)
    ingest_thread.start()
    assert fetched.wait(timeout=10)
    setup_thread = threading.Thread(target=setup)
    setup_thread.start()
    setup_thread.join(timeout=0.5)
    assert setup_thread.is_alive() and simulator.setup_calls == [], "setup must wait for the lock"

    release.set()
    ingest_thread.join(timeout=10)
    setup_thread.join(timeout=10)

    assert seen_at_simulator_call["rows"] == 2  # the stale rows were committed before setup went on
    rows = _telemetry_rows(seeded)
    assert not any("stale" in str(item) for items in rows.values() for item in items)  # and then removed
    assert outcome["receipt"].generation == 1
    assert _state(seeded).ready is True


def test_ingestion_that_starts_during_setup_fetches_nothing_until_setup_is_finished(
    evaluation_env: sa.Engine, seeded: SessionFactory
) -> None:
    simulator = FakeEvalSimulator()
    in_setup = threading.Event()
    release = threading.Event()

    def hold_setup(_kwargs: dict[str, Any]) -> None:
        in_setup.set()
        assert release.wait(timeout=10)

    simulator.on_setup = hold_setup
    outcome: dict[str, Any] = {}

    def setup() -> None:
        outcome["receipt"] = prepare_evaluation_run(evaluation_env, simulator, _request(seed=1))

    def ingest() -> None:
        with seeded() as db:
            outcome["counts"] = run_ingestion_cycle(db, simulator)

    setup_thread = threading.Thread(target=setup)
    setup_thread.start()
    assert in_setup.wait(timeout=10)
    ingest_thread = threading.Thread(target=ingest)
    ingest_thread.start()
    ingest_thread.join(timeout=0.5)
    assert ingest_thread.is_alive()
    assert simulator.get_logs_calls == [], "nothing may be fetched while setup holds the lock"

    release.set()
    setup_thread.join(timeout=10)
    ingest_thread.join(timeout=10)

    receipt = outcome["receipt"]
    assert outcome["counts"] == {"logs": 0, "metrics": 0, "deploys": 0}  # the baseline was already in
    with seeded() as db:
        from app.ingestion.evaluation import telemetry_counts

        counts = telemetry_counts(db)
    for entry in receipt.counts:
        assert counts[entry.service] == {"logs": entry.logs, "metrics": entry.metrics, "deploys": entry.deploys}
    assert _state(seeded).ready is True


# ---------------------------------------------------------------------------
# Automatic ingestion in evaluation mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("evaluation_mode", [True, False])
def test_the_background_ingestion_loop_is_off_only_in_evaluation_mode(
    monkeypatch: pytest.MonkeyPatch, evaluation_mode: bool
) -> None:
    calls: dict[str, int] = {"seed_services": 0, "runbooks": 0, "loop_started": 0}

    class _Session:
        def __enter__(self) -> "_Session":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    async def fake_loop() -> None:
        calls["loop_started"] += 1
        await asyncio.sleep(3600)

    monkeypatch.setattr(app_main.settings, "enable_background_jobs", True)
    monkeypatch.setattr(app_main.settings, "evaluation_mode", evaluation_mode)
    monkeypatch.setattr(app_main, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(
        app_main, "seed_services", lambda db: calls.__setitem__("seed_services", calls["seed_services"] + 1)
    )
    monkeypatch.setattr(
        app_main, "ingest_all_runbooks", lambda db, provider: calls.__setitem__("runbooks", calls["runbooks"] + 1)
    )
    monkeypatch.setattr(app_main, "get_embedding_provider", lambda: object())
    monkeypatch.setattr(app_main, "_ingestion_loop", fake_loop)

    async def run() -> None:
        async with app_main.lifespan(app_main.app):
            await asyncio.sleep(0.05)

    asyncio.run(run())

    assert calls["seed_services"] == 1 and calls["runbooks"] == 1  # startup seeding is unchanged
    assert calls["loop_started"] == (0 if evaluation_mode else 1)
