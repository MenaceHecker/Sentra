"""Tests for the shared ingestion lock and the evaluation-state boundary (session 4b.1).

Most tests here need rows to be visible across connections, so they use their
own committed sessions on the test engine rather than the rolled-back
db_session, and clean up after themselves. Everything is synthetic: fake
simulator clients, made-up data, no network and no credentials.
"""

import threading
import uuid
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from app.ingestion.evaluation import (
    EvaluationExpectation,
    EvaluationMismatch,
    EvaluationNotReady,
    delete_current_telemetry,
    get_state,
    invalidate_readiness,
    run_evaluation_ingestion_cycle,
    telemetry_counts,
    write_state,
)
from app.ingestion.locking import AdvisoryLock, IngestionBusyError
from app.ingestion.pipeline import run_ingestion_cycle
from app.models import (
    AuditLog,
    Deploy,
    EvaluationState,
    Evidence,
    Hypothesis,
    Incident,
    LogEntry,
    MetricPoint,
    Service,
    ToolCall,
    User,
)
from app.seed import seed_services
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.fakes import FakeSimSystemClient

T0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
OLDER = T0 - timedelta(days=1)
SERVICE = "checkout-service"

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
    with make_session() as db:
        seed_services(db)
    return make_session


def _log(ts: datetime, message: str) -> dict[str, Any]:
    return {"timestamp": ts.isoformat(), "level": "INFO", "message": message, "trace_id": message}


def _deploy(sha: str, ts: datetime, message: str = "deploy") -> dict[str, Any]:
    return {"sha": sha, "message": message, "deployed_at": ts.isoformat(), "deployed_by": "alice"}


def _metric(ts: datetime, value: float = 0.1) -> dict[str, Any]:
    return {"timestamp": ts.isoformat(), "metric_name": "error_rate", "value": value}


def _client(logs=None, metrics=None, deploys=None, **kwargs) -> FakeSimSystemClient:
    return FakeSimSystemClient(
        logs_by_service={SERVICE: list(logs or [])},
        metrics_by_service={SERVICE: list(metrics or [])},
        deploys_by_service={SERVICE: list(deploys or [])},
        **kwargs,
    )


def _count(session: Session, model: type) -> int:
    return session.scalar(sa.select(sa.func.count()).select_from(model))


def _lock_is_free(engine: sa.Engine) -> bool:
    """Probes from a brand-new connection. A pooled connection that still held the
    lock would answer "free" to itself, since session locks are re-entrant."""
    from sqlalchemy.pool import NullPool

    probe = sa.create_engine(engine.url, poolclass=NullPool)
    try:
        with AdvisoryLock(probe, timeout_seconds=0.3):
            return True
    except IngestionBusyError:
        return False
    finally:
        probe.dispose()


# ---------------------------------------------------------------------------
# The advisory lock
# ---------------------------------------------------------------------------


def test_lock_is_exclusive_and_free_again_after_exit(engine: sa.Engine) -> None:
    with AdvisoryLock(engine) as lock:
        assert lock.held
        with pytest.raises(IngestionBusyError):
            AdvisoryLock(engine, timeout_seconds=0.2).__enter__()
    assert not lock.held
    assert _lock_is_free(engine)


class _Interrupted(BaseException):
    """Stands in for an interrupt that lands after the server granted the lock."""


class _InterruptAfterGrant:
    """Wraps a real connection: runs the lock query for real, so the server
    grants the lock, then raises before the caller can see the answer."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.invalidated = False

    def execution_options(self, **options: Any) -> "_InterruptAfterGrant":
        self._real = self._real.execution_options(**options)
        return self

    def execute(self, statement: Any, params: Any = None) -> Any:
        self._real.execute(statement, params).scalar()
        raise _Interrupted

    def invalidate(self) -> None:
        self.invalidated = True
        self._real.invalidate()

    def close(self) -> None:
        self._real.close()


def test_an_interrupt_after_the_server_granted_the_lock_does_not_leave_it_held(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = sa.create_engine(engine.url)  # its own pool, so a leaked connection would stay out of everyone else's way
    real_connect = local.connect
    wrappers: list[_InterruptAfterGrant] = []

    def interrupted_connect() -> _InterruptAfterGrant:
        wrapper = _InterruptAfterGrant(real_connect())
        wrappers.append(wrapper)
        return wrapper

    monkeypatch.setattr(local, "connect", interrupted_connect)
    try:
        with pytest.raises(_Interrupted):
            AdvisoryLock(local).__enter__()

        assert wrappers[0].invalidated, "an uncertain acquisition must discard the connection"
        assert _lock_is_free(engine)
    finally:
        local.dispose()


def test_lock_is_released_when_the_body_raises(engine: sa.Engine) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with AdvisoryLock(engine):
            raise RuntimeError("boom")

    assert _lock_is_free(engine)


def test_lock_is_held_across_commits_and_rollbacks_on_other_sessions(engine: sa.Engine, seeded: SessionFactory) -> None:
    """A holder can run several transactions (invalidate, clean up, ingest) under one lock."""
    with AdvisoryLock(engine):
        with seeded() as first:
            write_state(first, run_id=uuid.uuid4(), generation=1, baseline_hash="h", reference_time=T0, ready=True)
            first.commit()
        assert not _lock_is_free(engine)

        with seeded() as second:
            delete_current_telemetry(second)
            second.rollback()
        assert not _lock_is_free(engine)

        with seeded() as third:
            invalidate_readiness(third, "between transactions")
            third.commit()
        assert not _lock_is_free(engine)

    assert _lock_is_free(engine)


def test_ingestion_that_cannot_take_the_lock_fetches_nothing(engine: sa.Engine, seeded: SessionFactory) -> None:
    client = _client(logs=[_log(T0, "a")])

    with AdvisoryLock(engine):
        with seeded() as db, pytest.raises(IngestionBusyError):
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr("app.ingestion.locking.get_settings", lambda: _fast_timeout())
                run_ingestion_cycle(db, client)

    assert client.get_logs_calls == []
    assert _lock_is_free(engine)


def _fast_timeout() -> Any:
    class _Settings:
        ingestion_lock_timeout_seconds = 0.2

    return _Settings()


# ---------------------------------------------------------------------------
# Ordinary ingestion: still the same, plus the lock
# ---------------------------------------------------------------------------


def test_ordinary_ingestion_needs_no_evaluation_state(engine: sa.Engine, seeded: SessionFactory) -> None:
    client = _client(logs=[_log(T0, "a")], metrics=[_metric(T0)], deploys=[_deploy("abc", T0)])

    with seeded() as db:
        counts = run_ingestion_cycle(db, client)

        assert counts == {"logs": 1, "metrics": 1, "deploys": 1}
        assert get_state(db) is None
    assert _lock_is_free(engine)


def test_failed_ingestion_rolls_back_everything_and_releases_the_lock(
    engine: sa.Engine, seeded: SessionFactory
) -> None:
    def fail_on_metrics(_service: str) -> None:
        raise RuntimeError("simulator went away mid-cycle")

    client = _client(logs=[_log(T0, "a")], metrics=[_metric(T0)], on_get_metrics=fail_on_metrics)

    with seeded() as db:
        with pytest.raises(RuntimeError, match="went away"):
            run_ingestion_cycle(db, client)
        # The same session, not a fresh one: the failure must have rolled it
        # back itself, not left staged rows for whoever uses the session next.
        assert _count(db, LogEntry) == 0

    with seeded() as check:
        assert _count(check, LogEntry) == 0  # the log staged before the failure did not survive
        assert _count(check, MetricPoint) == 0
    assert _lock_is_free(engine)


# ---------------------------------------------------------------------------
# Cleanup and the baseline that follows it
# ---------------------------------------------------------------------------


def test_cleanup_lets_a_baseline_with_older_timestamps_and_a_reused_sha_ingest(
    engine: sa.Engine, seeded: SessionFactory
) -> None:
    first_batch = _client(
        logs=[_log(T0, "stale-log")],
        metrics=[_metric(T0, 0.9)],
        deploys=[_deploy("aaa1111", T0, "stale deploy"), _deploy("bbb2222", T0, "only in the old batch")],
    )
    with seeded() as db:
        run_ingestion_cycle(db, first_batch)

    baseline = _client(
        logs=[_log(OLDER, "baseline-log")],
        metrics=[_metric(OLDER, 0.01)],
        deploys=[_deploy("aaa1111", OLDER, "baseline deploy with a reused sha")],
    )

    # Control: without cleanup the older logs and the reused sha are skipped as already seen.
    with seeded() as db:
        assert run_ingestion_cycle(db, baseline) == {"logs": 0, "metrics": 0, "deploys": 0}

    with AdvisoryLock(engine):
        with seeded() as db:
            removed = delete_current_telemetry(db)
            db.commit()
        assert removed == {"logs": 1, "metrics": 1, "deploys": 2}
        with seeded() as db:
            from app.ingestion.pipeline import ingest_services

            assert ingest_services(db, baseline) == {"logs": 1, "metrics": 1, "deploys": 1}
            db.commit()

    with seeded() as check:
        assert [m for (m,) in check.execute(sa.select(LogEntry.message))] == ["baseline-log"]
        assert [m for (m,) in check.execute(sa.select(Deploy.message))] == ["baseline deploy with a reused sha"]
        assert check.scalar(sa.select(Deploy.sha).where(Deploy.sha == "bbb2222")) is None  # stale deploy is gone


def test_cleanup_leaves_historical_investigation_records_alone(seeded: SessionFactory) -> None:
    with seeded() as db:
        user = User(email=f"history+{uuid.uuid4()}@example.com", hashed_password="x")
        db.add(user)
        db.flush()
        incident = Incident(user_id=user.id, title="an earlier investigation")
        db.add(incident)
        db.flush()
        tool_call = ToolCall(incident_id=incident.id, tool_name="query_logs", tool_input_json="{}")
        db.add(tool_call)
        db.flush()
        db.add(Evidence(incident_id=incident.id, tool_call_id=tool_call.id, evidence_type="log", summary="s"))
        db.add(Hypothesis(incident_id=incident.id, summary="h", confidence="low"))
        db.add(AuditLog(incident_id=incident.id, actor="system", action="investigation_started"))
        db.commit()
        run_ingestion_cycle(db, _client(logs=[_log(T0, "a")], deploys=[_deploy("abc", T0)]))

    with seeded() as db:
        delete_current_telemetry(db)
        db.commit()

    with seeded() as check:
        assert _count(check, LogEntry) == 0 and _count(check, Deploy) == 0
        for model in (User, Incident, ToolCall, Evidence, Hypothesis, AuditLog):
            assert _count(check, model) == 1, model.__name__


def test_telemetry_counts_are_per_service(seeded: SessionFactory) -> None:
    client = _client(logs=[_log(T0, "a"), _log(T0 + timedelta(seconds=1), "b")], deploys=[_deploy("abc", T0)])
    with seeded() as db:
        run_ingestion_cycle(db, client)

    with seeded() as db:
        counts = telemetry_counts(db)

    assert counts[SERVICE] == {"logs": 2, "metrics": 0, "deploys": 1}
    assert counts["payments-service"] == {"logs": 0, "metrics": 0, "deploys": 0}


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_state_persists_across_sessions_and_is_a_single_row(seeded: SessionFactory) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        write_state(db, run_id=run_id, generation=3, baseline_hash="a" * 64, reference_time=T0, ready=True)
        db.commit()

    with seeded() as other:
        state = get_state(other)
        assert (state.run_id, state.generation, state.baseline_hash, state.ready) == (run_id, 3, "a" * 64, True)
        assert state.reference_time == T0

    new_run = uuid.uuid4()
    with seeded() as db:
        write_state(db, run_id=new_run, generation=4, baseline_hash="b" * 64, reference_time=OLDER, ready=False)
        db.commit()
    with seeded() as other:
        assert _count(other, EvaluationState) == 1
        assert get_state(other).run_id == new_run


def test_invalidation_persists_and_needs_an_existing_state(seeded: SessionFactory) -> None:
    with seeded() as db:
        assert invalidate_readiness(db, "nothing to invalidate") is False

        write_state(db, run_id=uuid.uuid4(), generation=1, baseline_hash="h", reference_time=T0, ready=True)
        db.commit()
        assert invalidate_readiness(db, "setup starting") is True
        db.commit()

    with seeded() as other:
        state = get_state(other)
        assert state.ready is False
        assert state.invalidated_reason == "setup starting"


def test_a_second_state_row_is_rejected_by_the_database(seeded: SessionFactory) -> None:
    with seeded() as db:
        db.add(
            EvaluationState(id=2, run_id=uuid.uuid4(), generation=1, baseline_hash="h", reference_time=T0, ready=True)
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_uncommitted_state_changes_are_not_visible_to_other_sessions(seeded: SessionFactory) -> None:
    with seeded() as db:
        write_state(db, run_id=uuid.uuid4(), generation=1, baseline_hash="h", reference_time=T0, ready=True)
        with seeded() as other:
            assert get_state(other) is None
        db.rollback()
    with seeded() as other:
        assert get_state(other) is None


# ---------------------------------------------------------------------------
# Evaluation ingestion refuses what it should
# ---------------------------------------------------------------------------


def _ready_state(db: Session, run_id: uuid.UUID, generation: int = 1, ready: bool = True) -> None:
    write_state(db, run_id=run_id, generation=generation, baseline_hash="h", reference_time=T0, ready=ready)
    db.commit()


def _status(generation: int = 1, ready: bool = True) -> dict[str, Any]:
    return {"ready": ready, "generation": generation}


def test_evaluation_ingestion_runs_when_state_and_simulator_agree(engine: sa.Engine, seeded: SessionFactory) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        _ready_state(db, run_id)
    client = _client(logs=[_log(T0, "a")], eval_status=_status())

    with seeded() as db:
        counts = run_evaluation_ingestion_cycle(db, client, EvaluationExpectation(run_id, 1))

    assert counts["logs"] == 1
    with seeded() as check:
        assert _count(check, LogEntry) == 1
    assert client.eval_status_calls == 2  # before the fetch and again before the commit
    assert _lock_is_free(engine)


@pytest.mark.parametrize(
    ("setup", "expected_error"),
    [
        ("absent", EvaluationNotReady),
        ("not_ready", EvaluationNotReady),
        ("other_run", EvaluationMismatch),
        ("other_generation", EvaluationMismatch),
    ],
)
def test_evaluation_ingestion_rejects_missing_or_wrong_stored_state_before_fetching(
    engine: sa.Engine, seeded: SessionFactory, setup: str, expected_error: type[Exception]
) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        if setup == "not_ready":
            _ready_state(db, run_id, ready=False)
        elif setup == "other_run":
            _ready_state(db, uuid.uuid4())
        elif setup == "other_generation":
            _ready_state(db, run_id, generation=2)
    client = _client(logs=[_log(T0, "a")], eval_status=_status())

    with seeded() as db, pytest.raises(expected_error):
        run_evaluation_ingestion_cycle(db, client, EvaluationExpectation(run_id, 1))

    assert client.get_logs_calls == [] and client.eval_status_calls == 0
    with seeded() as check:
        assert _count(check, LogEntry) == 0
    assert _lock_is_free(engine)


@pytest.mark.parametrize("status", [_status(generation=2), _status(ready=False)])
def test_evaluation_ingestion_rejects_a_simulator_that_is_not_the_expected_ready_generation(
    engine: sa.Engine, seeded: SessionFactory, status: dict[str, Any]
) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        _ready_state(db, run_id)
    client = _client(logs=[_log(T0, "a")], eval_status=status)

    with seeded() as db, pytest.raises((EvaluationMismatch, EvaluationNotReady)):
        run_evaluation_ingestion_cycle(db, client, EvaluationExpectation(run_id, 1))

    assert client.get_logs_calls == []
    # The stored batch no longer matches the simulator, so readiness is dropped
    # durably, visible from a fresh session.
    with seeded() as fresh:
        state = get_state(fresh)
        assert state.ready is False
        assert "simulator" in state.invalidated_reason
    assert _lock_is_free(engine)


@pytest.mark.parametrize("failure", ["invalidate_after_update", "commit"])
def test_a_failed_invalidation_is_rolled_back_before_the_lock_is_released(
    engine: sa.Engine, seeded: SessionFactory, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Persisting the invalidation is a new transaction. If it fails part-way, it
    must not be left open holding the state row's lock, and the original error
    (the simulator moving on) is the one the caller sees."""
    from app.ingestion import evaluation

    run_id = uuid.uuid4()
    with seeded() as setup_session:
        _ready_state(setup_session, run_id)
    client = _client(logs=[_log(T0, "a")], eval_status=_status(generation=2))

    with seeded() as db:
        if failure == "invalidate_after_update":
            real_invalidate = evaluation.invalidate_readiness

            def update_then_fail(session: Session, reason: str) -> bool:
                real_invalidate(session, reason)  # the UPDATE is flushed, so the row is now locked
                raise RuntimeError("invalidation failed after the update")

            monkeypatch.setattr(evaluation, "invalidate_readiness", update_then_fail)
        else:
            real_commit = db.commit
            calls = {"count": 0}

            def failing_commit() -> None:
                calls["count"] += 1
                if calls["count"] == 1:  # the invalidation's commit; the ingest commit is never reached
                    raise RuntimeError("commit failed")
                real_commit()

            monkeypatch.setattr(db, "commit", failing_commit)

        with pytest.raises(EvaluationMismatch):  # the original error, not the invalidation's
            run_evaluation_ingestion_cycle(db, client, EvaluationExpectation(run_id, 1))

        # Still inside the session: nothing may be left open or locked.
        assert not db.in_transaction()
        with seeded() as other:
            other.execute(sa.select(EvaluationState).with_for_update(nowait=True))  # raises if still locked
            other.rollback()
        assert db.scalar(sa.select(sa.func.count()).select_from(EvaluationState)) == 1  # session is reusable

    assert _lock_is_free(engine)


def test_a_reused_session_does_not_trust_a_cached_copy_of_the_state(seeded: SessionFactory) -> None:
    run_id = uuid.uuid4()
    with seeded() as setup_session:
        _ready_state(setup_session, run_id)

    reader = seeded()
    cached = get_state(reader)  # a strong reference keeps it in the session's identity map
    assert cached.ready is True

    with seeded() as other:
        invalidate_readiness(other, "another session invalidated it")
        other.commit()

    client = _client(logs=[_log(T0, "a")], eval_status=_status())
    with pytest.raises(EvaluationNotReady, match="not ready"):
        run_evaluation_ingestion_cycle(reader, client, EvaluationExpectation(run_id, 1))

    assert client.get_logs_calls == []
    assert cached.ready is False  # the cached object was refreshed from what is committed
    reader.close()


@pytest.mark.parametrize("setup", ["other_run", "other_generation"])
def test_a_caller_with_the_wrong_expectation_does_not_invalidate_a_good_batch(
    seeded: SessionFactory, setup: str
) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        _ready_state(db, run_id, generation=2 if setup == "other_generation" else 1)
    wrong = EvaluationExpectation(uuid.uuid4(), 1) if setup == "other_run" else EvaluationExpectation(run_id, 1)
    client = _client(eval_status=_status(generation=2 if setup == "other_generation" else 1))

    with seeded() as db, pytest.raises(EvaluationMismatch):
        run_evaluation_ingestion_cycle(db, client, wrong)

    with seeded() as fresh:
        assert get_state(fresh).ready is True  # the batch itself is fine, the caller was wrong


def test_a_simulator_generation_change_during_the_fetch_discards_what_was_fetched(
    engine: sa.Engine, seeded: SessionFactory
) -> None:
    run_id = uuid.uuid4()
    with seeded() as db:
        _ready_state(db, run_id)
    client = _client(
        logs=[_log(T0, "fetched from the old generation")],
        eval_status_hook=lambda call: _status(generation=1 if call == 1 else 2),
    )

    with seeded() as db:
        with pytest.raises(EvaluationMismatch):
            run_evaluation_ingestion_cycle(db, client, EvaluationExpectation(run_id, 1))
        assert _count(db, LogEntry) == 0  # rolled back in the same session

    with seeded() as fresh:
        state = get_state(fresh)
        assert state.ready is False  # and the stale batch is marked, durably
        assert "generation" in state.invalidated_reason

    assert client.get_logs_calls  # it did fetch, then refused to commit
    with seeded() as check:
        assert _count(check, LogEntry) == 0
    assert _lock_is_free(engine)


# ---------------------------------------------------------------------------
# Barriers: stale fetched data cannot commit after a completed cleanup
# ---------------------------------------------------------------------------


def test_stale_fetched_data_cannot_land_after_a_completed_cleanup(engine: sa.Engine, seeded: SessionFactory) -> None:
    """Ingestion A has fetched stale data and is held mid-cycle. A setup stand-in B
    needs the same lock, so it must wait. Once it has the lock, A's rows are already
    committed (B sees them before cleaning), and the cleanup then removes them, so
    only B's baseline is left. Ordering is judged from what B observes inside the
    lock and from the final rows, not from the order threads happened to log."""
    stale_client = _client(logs=[_log(T0, "stale")], deploys=[_deploy("stale01", T0, "stale deploy")])
    fetched = threading.Event()
    release = threading.Event()
    b_has_lock = threading.Event()
    seen_by_b: dict[str, Any] = {}

    def hold_after_fetch(_service: str) -> None:
        fetched.set()
        assert release.wait(timeout=10)

    stale_client.on_get_logs = hold_after_fetch

    def ingest_a() -> None:
        with seeded() as db:
            run_ingestion_cycle(db, stale_client)

    baseline_client = _client(logs=[_log(OLDER, "baseline")], deploys=[_deploy("base001", OLDER, "baseline deploy")])

    def setup_b() -> None:
        with AdvisoryLock(engine, timeout_seconds=15):
            b_has_lock.set()
            with seeded() as db:
                seen_by_b["logs_before_cleanup"] = _count(db, LogEntry)
                seen_by_b["deploys_before_cleanup"] = _count(db, Deploy)
                delete_current_telemetry(db)
                db.commit()
            with seeded() as db:
                from app.ingestion.pipeline import ingest_services

                ingest_services(db, baseline_client)
                db.commit()

    thread_a = threading.Thread(target=ingest_a)
    thread_a.start()
    assert fetched.wait(timeout=10)

    thread_b = threading.Thread(target=setup_b)
    thread_b.start()
    assert not b_has_lock.wait(timeout=0.5), "setup must not get the lock while ingestion holds it"

    release.set()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)

    # B got the lock only after A committed: A's stale rows were there to be removed.
    assert seen_by_b == {"logs_before_cleanup": 1, "deploys_before_cleanup": 1}
    with seeded() as check:
        assert [m for (m,) in check.execute(sa.select(LogEntry.message))] == ["baseline"]
        assert [s for (s,) in check.execute(sa.select(Deploy.sha))] == ["base001"]
    assert _lock_is_free(engine)


def test_ingestion_that_starts_while_setup_holds_the_lock_fetches_only_after_the_cleanup(
    engine: sa.Engine, seeded: SessionFactory
) -> None:
    client = _client(logs=[_log(T0, "stale")])
    result: dict[str, Any] = {}
    started = threading.Event()

    def ingest() -> None:
        started.set()
        with seeded() as db:
            result["counts"] = run_ingestion_cycle(db, client)

    with AdvisoryLock(engine):
        thread = threading.Thread(target=ingest)
        thread.start()
        assert started.wait(timeout=10)
        thread.join(timeout=0.5)
        assert thread.is_alive()
        assert client.get_logs_calls == [], "nothing may be fetched while setup holds the lock"

        # What setup does under the lock: replace the simulator's data, then clean up.
        client.logs_by_service[SERVICE] = [_log(OLDER, "baseline")]
        with seeded() as db:
            delete_current_telemetry(db)
            db.commit()

    thread.join(timeout=10)

    assert result["counts"]["logs"] == 1
    with seeded() as check:
        assert [m for (m,) in check.execute(sa.select(LogEntry.message))] == ["baseline"]
    assert _lock_is_free(engine)


# ---------------------------------------------------------------------------
# Simulator client: exact HTTP 200
# ---------------------------------------------------------------------------


def _eval_client(handler: Callable[[Any], Any]):
    import httpx
    from app.ingestion.sim_client import SimSystemClient

    client = SimSystemClient(base_url="http://simulator.test")
    client._client = httpx.Client(base_url="http://simulator.test", transport=httpx.MockTransport(handler))
    return client


def _json_response(status: int, body: dict[str, Any]) -> Any:
    import httpx

    return httpx.Response(status, json=body)


def test_eval_setup_succeeds_only_on_exactly_200_with_ready_true() -> None:
    seen: dict[str, Any] = {}

    def handler(request: Any) -> Any:
        seen["path"] = request.url.path
        seen["token"] = request.headers.get("x-eval-setup-token")
        seen["body"] = request.content
        return _json_response(200, {"ready": True, "generation": 5, "snapshot_hash": "h"})

    result = _eval_client(handler).eval_setup(seed=7, reference_time=T0, token="test-token-not-real")

    assert result["generation"] == 5
    assert seen["path"] == "/eval/setup"
    assert seen["token"] == "test-token-not-real"
    assert b'"seed":7' in seen["body"].replace(b" ", b"")


@pytest.mark.parametrize("status_code", [201, 202, 204, 301, 401, 404, 422, 500, 503])
def test_eval_setup_rejects_every_status_but_exactly_200(status_code: int) -> None:
    from app.ingestion.sim_client import SimulatorSetupError

    client = _eval_client(lambda request: _json_response(status_code, {"ready": True, "generation": 1}))

    with pytest.raises(SimulatorSetupError, match=str(status_code)):
        client.eval_setup(seed=1, reference_time=T0, token="test-token-not-real")


@pytest.mark.parametrize("body", [{"ready": False}, {"generation": 1}, {"ready": "true"}])
def test_eval_setup_rejects_a_200_that_is_not_ready(body: dict[str, Any]) -> None:
    from app.ingestion.sim_client import SimulatorSetupError

    client = _eval_client(lambda request: _json_response(200, body))

    with pytest.raises(SimulatorSetupError, match="ready"):
        client.eval_setup(seed=1, reference_time=T0, token="test-token-not-real")


def test_eval_status_requires_exactly_200() -> None:
    from app.ingestion.sim_client import SimulatorSetupError

    ok = _eval_client(lambda request: _json_response(200, {"ready": True, "generation": 2}))
    assert ok.get_eval_status(token="test-token-not-real")["generation"] == 2

    with pytest.raises(SimulatorSetupError):
        _eval_client(lambda request: _json_response(204, {})).get_eval_status(token="test-token-not-real")
