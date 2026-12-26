"""Evaluation-state service boundary (TASKS.md item 6, session 4b.1).

What exists here, for session 4b.2 to build the setup orchestration on:

  * get_state / write_state / invalidate_readiness: the one-row metadata
    that says which simulator setup the current telemetry batch came from
    and whether it is ready. None of them commits; the caller commits, so a
    holder of the advisory lock can run invalidate, cleanup and ingest as
    separate transactions under one lock.
  * delete_current_telemetry: the cleanup primitive. It removes the whole
    current batch (logs, metrics, deploys) and nothing else. Incidents,
    evidence, tool calls, hypotheses, citations and audit entries are
    historical investigation records and are never touched.
  * telemetry_counts: per-service counts, to compare against the counts the
    simulator's setup response reports.
  * ingest_evaluation_locked / run_evaluation_ingestion_cycle: ingestion that
    refuses to run unless the stored state is present, ready and matches the
    expected run and generation, and that the simulator still reports the same
    generation both before the fetch and before the commit.

Ordinary demo ingestion (pipeline.run_ingestion_cycle) does not use any of
the checks above and is unchanged apart from taking the shared lock.

Contract and its limit. The guarantee that no stale simulator data can commit
holds when every simulator setup goes through code that holds the shared
advisory lock for the whole setup (session 4b.2's orchestrator). The two
simulator status checks around the fetch are a tripwire for a setup that did
not, not a guarantee: a setup that bypasses the lock and lands after the final
check but before the commit cannot be detected from here. Exclusivity is
therefore a deployment and caller requirement, not something enforced by a
credential boundary: ingestion's own status calls use the same simulator
credential that setup accepts, so holding the credential does not prove a
caller took the lock. The requirement is that nothing but the 4b.2
orchestrator, which holds the lock for the whole setup, ever calls the
simulator's setup route, and that the credential is kept out of agent, demo and
investigation code. The per-run generation check before and after each
investigation (item 8) is what closes the rest.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.ingestion.locking import AdvisoryLock, engine_of
from app.ingestion.pipeline import ingest_services
from app.ingestion.sim_client import SimEvalClientProtocol
from app.models import Deploy, EvaluationState, LogEntry, MetricPoint, Service

logger = logging.getLogger(__name__)

STATE_ROW_ID = 1


class EvaluationStateError(RuntimeError):
    """Evaluation ingestion was refused. Nothing was committed."""


class EvaluationNotReady(EvaluationStateError):
    """No evaluation state is stored, or it is marked not ready."""


class EvaluationMismatch(EvaluationStateError):
    """The stored or simulator state is not the run and generation that was expected."""


class SimulatorNotReady(EvaluationNotReady):
    """The simulator reports it is not ready. The stored batch can no longer be trusted."""


class SimulatorGenerationChanged(EvaluationMismatch):
    """The simulator is on a different generation than the stored batch. The stored batch is stale."""


@dataclass(frozen=True)
class EvaluationExpectation:
    run_id: uuid.UUID
    generation: int


def get_state(db: Session) -> EvaluationState | None:
    # populate_existing: a session reused from before the lock was taken may
    # hold a cached copy. Always read what is committed now, never the cache.
    return db.get(EvaluationState, STATE_ROW_ID, populate_existing=True)


def write_state(
    db: Session,
    *,
    run_id: uuid.UUID,
    generation: int,
    baseline_hash: str,
    reference_time: datetime,
    ready: bool,
    reason: str | None = None,
) -> EvaluationState:
    """Creates or replaces the single state row. Flushes, does not commit."""
    state = get_state(db)
    if state is None:
        state = EvaluationState(id=STATE_ROW_ID)
        db.add(state)
    state.run_id = run_id
    state.generation = generation
    state.baseline_hash = baseline_hash
    state.reference_time = reference_time
    state.ready = ready
    state.invalidated_reason = reason
    db.flush()
    return state


def invalidate_readiness(db: Session, reason: str) -> bool:
    """Marks the current batch not ready. Returns False if there is no state to mark.

    Flushes, does not commit. Called first by a setup, so nothing can ingest
    against the old batch while the new one is being built.
    """
    state = get_state(db)
    if state is None:
        return False
    state.ready = False
    state.invalidated_reason = reason[:255]
    db.flush()
    return True


def delete_current_telemetry(db: Session) -> dict[str, int]:
    """Deletes the whole current telemetry batch. Flushes, does not commit.

    Logs and metrics are timestamp-cursored and deploys are deduplicated by
    sha, so clearing all three is what lets a baseline with older
    timestamps, or one that reuses a sha, ingest cleanly instead of being
    skipped as already seen.
    """
    removed = {
        "logs": db.execute(delete(LogEntry)).rowcount,
        "metrics": db.execute(delete(MetricPoint)).rowcount,
        "deploys": db.execute(delete(Deploy)).rowcount,
    }
    db.flush()
    return removed


def telemetry_counts(db: Session) -> dict[str, dict[str, int]]:
    """Per-service row counts for logs, metrics and deploys, keyed by service name."""
    counts: dict[str, dict[str, int]] = {}
    for service in db.scalars(select(Service)).all():
        counts[service.name] = {
            "logs": db.scalar(select(func.count()).select_from(LogEntry).where(LogEntry.service_id == service.id)),
            "metrics": db.scalar(
                select(func.count()).select_from(MetricPoint).where(MetricPoint.service_id == service.id)
            ),
            "deploys": db.scalar(select(func.count()).select_from(Deploy).where(Deploy.service_id == service.id)),
        }
    return counts


def _check_stored_state(db: Session, expected: EvaluationExpectation) -> EvaluationState:
    state = get_state(db)
    if state is None:
        raise EvaluationNotReady("no evaluation state is stored")
    if not state.ready:
        raise EvaluationNotReady(f"evaluation state is not ready ({state.invalidated_reason or 'no reason recorded'})")
    if state.run_id != expected.run_id:
        raise EvaluationMismatch("stored evaluation run is not the expected run")
    if state.generation != expected.generation:
        raise EvaluationMismatch(f"stored simulator generation is {state.generation}, expected {expected.generation}")
    return state


def _check_simulator(client: SimEvalClientProtocol, state: EvaluationState, moment: str) -> None:
    status = client.get_eval_status()
    if status.get("ready") is not True:
        raise SimulatorNotReady(f"simulator is not ready {moment}")
    if status.get("generation") != state.generation:
        raise SimulatorGenerationChanged(
            f"simulator generation is {status.get('generation')} {moment}, stored state is {state.generation}"
        )


def ingest_evaluation_locked(
    db: Session, client: SimEvalClientProtocol, expected: EvaluationExpectation
) -> dict[str, int]:
    """One evaluation ingestion cycle for a caller that already holds the lock.

    Stages rows but does not commit. If it raises SimulatorNotReady or
    SimulatorGenerationChanged, the caller must roll back, then persist
    invalidate_readiness and commit while still holding the lock (the wrapper
    below does exactly that). Refuses if the stored state is absent,
    not ready or for another run or generation, or if the simulator's
    generation differs from the stored one before the fetch or again before
    the caller commits. The second check is what catches a simulator setup
    that bypassed the lock while this cycle was fetching.
    """
    state = _check_stored_state(db, expected)
    _check_simulator(client, state, "before the fetch")
    counts = ingest_services(db, client)
    _check_simulator(client, state, "after the fetch")
    return counts


def run_evaluation_ingestion_cycle(
    db: Session,
    client: SimEvalClientProtocol,
    expected: EvaluationExpectation,
    *,
    while_locked: Callable[[], None] | None = None,
    after_commit: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Evaluation ingestion with the shared lock: taken before the state is read
    or anything is fetched, held through commit or rollback.

    `while_locked`, when given, runs once the lock is held and before anything is fetched. A harness uses it
    to change the simulator (inject a scenario, tick the clock) under the same lock the ingestion then
    uses, so one lock covers the whole step and nothing has to take it a second time. It runs only after
    the stored state and the simulator have been checked against `expected`, so a superseding setup is
    refused before anything is changed. `after_commit` runs after the commit and before the lock is
    released, so a checkpoint taken there cannot include anyone else's change. Neither may take the lock
    itself; this function is the only lock holder."""
    with AdvisoryLock(engine_of(db.get_bind())):
        try:
            if while_locked is not None:
                state = _check_stored_state(db, expected)
                _check_simulator(client, state, "before the change")
                while_locked()
            counts = ingest_evaluation_locked(db, client, expected)
            db.commit()
            if after_commit is not None:
                after_commit()
            return counts
        except BaseException as exc:
            db.rollback()
            if isinstance(exc, SimulatorNotReady | SimulatorGenerationChanged):
                # The simulator moved on, so the stored batch is stale. Say so
                # durably before the lock is released, so nobody ingests or
                # investigates against it until a setup makes it ready again.
                try:
                    invalidate_readiness(db, str(exc))
                    db.commit()
                except BaseException as invalidation_error:
                    # Roll the new transaction back too, so its row lock is gone
                    # and the session is usable, before the advisory lock is
                    # released. The original error is the one that matters.
                    db.rollback()
                    if not isinstance(invalidation_error, Exception):
                        raise
                    logger.error("could not persist readiness invalidation: %s", invalidation_error)
            raise
