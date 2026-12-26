"""Evaluation setup orchestration (TASKS.md item 6, session 4b.2).

prepare_evaluation_run() is the one place a benchmark run's telemetry is reset.
It is a plain function, not an HTTP route, so nothing outside the harness can
reach it, and it is never an agent tool.

What it does, in order, holding ONE shared advisory lock from the first step to
the last (including every commit and rollback, and the failure bookkeeping):

  1. invalidate    mark the stored batch not ready and commit
  2. simulator     ask the simulator for a seeded baseline with the clock
                   frozen. Needs this call's exact HTTP 200 and ready=true
  3. validate      the setup receipt (generation, hash, reference time, service
                   set, counts, echoed parameters) and the simulator's status
                   (ready, same generation, same hash)
  4. cleanup       delete the whole current telemetry batch and commit
  5. ingest        fetch the baseline with ingest_services, no timer involved
  6. verify        backend row counts equal the setup's counts, and the
                   simulator's status still shows the same generation and hash
  7. publish       write the ready state

Steps 5 to 7 are one transaction: the baseline rows and the ready flag commit
together or not at all. The state is never marked ready to make ingestion
work. The backend cannot recompute the simulator's snapshot hash from its own
rows, so verification compares counts with the setup response and compares the
simulator's status with the simulator's own receipt.

On any failure the current transaction is rolled back, a not-ready state is
persisted where it can be, the lock is released, and EvaluationSetupError is
raised. A receipt is only ever returned for a setup that completed every step.

What the durable "not ready" guarantee does not cover. Failures before the
lock is held (invalid configuration, a request that does not validate, the
lock timing out, an unreachable database) happen before anything is changed, so
the previous stored state is left exactly as it was, and may still say ready
for the previous run. Likewise, if the very first step (invalidation) cannot be
written, nothing has changed yet. In all of those cases the caller must treat
the exception itself as "not ready" and must not fall back on the stored state
or on any earlier receipt. If the database becomes unreachable partway through,
the not-ready marker cannot be written either, and the same rule applies.

One more case: every step can succeed, the ready state can be published, and
only then releasing the lock fails. The lock's connection is discarded, so the
server drops the lock, but this call can no longer vouch for the run. It raises
EvaluationSetupError("unlock") with no receipt and marks the state not ready,
but only if the stored state is still this run's (a conditional UPDATE), since
another setup may have started the moment the lock freed. The baseline rows stay
in place, and the caller must run setup again before investigating.

Setup exclusivity is a caller and deployment requirement, not a credential
boundary: the simulator's setup credential is shared with ingestion's status
calls, so nothing here can prove a caller took the lock. Only this function
should call the simulator's setup route.
"""

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.ingestion.evaluation import (
    STATE_ROW_ID,
    delete_current_telemetry,
    get_state,
    invalidate_readiness,
    telemetry_counts,
    write_state,
)
from app.ingestion.locking import AdvisoryLock, IngestionBusyError
from app.ingestion.pipeline import ingest_services
from app.ingestion.sim_client import SimSetupClientProtocol
from app.models import EvaluationState, Service

logger = logging.getLogger(__name__)

# The simulator emits request_count, error_rate and latency_p50_ms every tick.
# If that ever changes, this sanity check fails loudly instead of passing.
METRICS_PER_TICK = 3
_HASH = re.compile(r"[0-9a-f]{64}")


def _is_int(value: Any) -> bool:
    """A real integer: not a bool (True == 1) and not a float (4.0 == 4)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class EvaluationSetupError(RuntimeError):
    """Setup did not complete. No receipt exists. `stage` says where it stopped."""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(f"evaluation setup failed at {stage}: {message}")
        self.stage = stage


class EvaluationConfigError(EvaluationSetupError):
    """Evaluation mode, the dedicated database, or the request itself is not acceptable. Nothing was touched."""

    def __init__(self, message: str) -> None:
        super().__init__("config", message)


@dataclass(frozen=True)
class SetupRequest:
    seed: int
    reference_time: datetime
    baseline_ticks: int = 30
    tick_interval_seconds: float = 2.0
    deploys_per_service: int = 6
    run_id: uuid.UUID = field(default_factory=uuid.uuid4)
    # A fixture artifact (held outside the repository, on the simulator side) that supplies the whole
    # observed window. When set, baseline_ticks and tick_interval_seconds are the simulator's to report
    # rather than ours to dictate, and the receipt checks that follow the fixture contract instead.
    fixture_id: str | None = None


@dataclass(frozen=True)
class ServiceCounts:
    service: str
    logs: int
    metrics: int
    deploys: int


@dataclass(frozen=True)
class SetupReceipt:
    """What a completed setup produced. Plain values only: no session, no ORM
    object, nothing that can change under the holder. Always for a clock that
    the simulator froze, since setup forces that."""

    run_id: uuid.UUID
    generation: int
    baseline_hash: str
    reference_time: datetime
    seed: int
    baseline_ticks: int
    tick_interval_seconds: float
    deploys_per_service: int
    counts: tuple[ServiceCounts, ...]
    fixture_id: str = ""  # empty when no fixture was used, so the receipt keeps plain value types
    # The fixture's version, or the generator's for a generated setup. Empty when the simulator reports none.
    fixture_version: str = ""


def _check_environment(engine: Engine, request: SetupRequest) -> None:
    settings = get_settings()
    if not settings.evaluation_mode:
        raise EvaluationConfigError("evaluation mode is off")
    dedicated = settings.evaluation_database_name
    if not dedicated:
        raise EvaluationConfigError("no dedicated evaluation database is configured")
    if engine.url.database != dedicated:
        raise EvaluationConfigError(
            f"engine is connected to database {engine.url.database!r}, not the dedicated {dedicated!r}"
        )
    if request.reference_time.tzinfo is None:
        raise EvaluationConfigError("reference_time must include a timezone")
    if request.baseline_ticks < 1:
        raise EvaluationConfigError("baseline_ticks must be at least 1")
    if request.tick_interval_seconds <= 0:
        raise EvaluationConfigError("tick_interval_seconds must be positive")
    if request.deploys_per_service < 0:
        raise EvaluationConfigError("deploys_per_service must not be negative")


def _parse_time(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} is missing or not a string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{name} has no timezone")
    return parsed


def _validate_receipt(
    response: Mapping[str, Any], request: SetupRequest, backend_services: set[str]
) -> tuple[int, str, tuple[ServiceCounts, ...]]:
    """Checks the setup response against the request and the backend's services.
    Raises ValueError with the first problem found."""
    if response.get("ready") is not True:
        raise ValueError("response does not say ready")
    generation = response.get("generation")
    if not _is_int(generation) or generation < 1:
        raise ValueError("generation is missing or not a positive integer")
    baseline_hash = response.get("snapshot_hash")
    if not isinstance(baseline_hash, str) or not _HASH.fullmatch(baseline_hash):
        raise ValueError("snapshot_hash is missing or not a 64-character lowercase hex digest")
    if _parse_time(response.get("reference_time"), "reference_time") != request.reference_time:
        raise ValueError("reference_time does not match the request")
    seed = response.get("seed")
    if not _is_int(seed) or seed != request.seed:
        raise ValueError("seed is not an integer equal to the request's")
    ticks = response.get("baseline_ticks")
    interval = response.get("tick_interval_seconds")
    if request.fixture_id is None:
        if not _is_int(ticks) or ticks != request.baseline_ticks:
            raise ValueError("baseline_ticks is not an integer equal to the request's")
        if not _is_number(interval) or interval != request.tick_interval_seconds:
            raise ValueError("tick_interval_seconds is not a number equal to the request's")
        if response.get("fixture_id") is not None:
            raise ValueError("the simulator reports a fixture that was not requested")
        generator = response.get("fixture_version")
        if generator is not None and not (isinstance(generator, str) and generator):
            raise ValueError("fixture_version is not a version string")
    else:
        if not _is_int(ticks) or ticks < 1:
            raise ValueError("baseline_ticks is missing or not a positive integer")
        if not _is_number(interval) or interval <= 0:
            raise ValueError("tick_interval_seconds is missing or not a positive number")
        if response.get("fixture_id") != request.fixture_id:
            raise ValueError("fixture_id does not match the request")
        version = response.get("fixture_version")
        if not isinstance(version, str) or not version:
            raise ValueError("fixture_version is missing")
    if response.get("freeze_clock") is not True:
        raise ValueError("the simulator did not freeze its clock")

    services = response.get("services")
    if not isinstance(services, Mapping):
        raise ValueError("services are missing")
    if set(services) != backend_services:
        raise ValueError(f"service set {sorted(services)} does not match the backend's {sorted(backend_services)}")
    counts: list[ServiceCounts] = []
    for name in sorted(services):
        entry = services[name]
        values = {key: entry.get(key) if isinstance(entry, Mapping) else None for key in ("logs", "metrics", "deploys")}
        if any(not _is_int(v) or v < 0 for v in values.values()):
            raise ValueError(f"counts for {name} are missing or negative")
        if request.fixture_id is None:
            if values["metrics"] != METRICS_PER_TICK * request.baseline_ticks:
                raise ValueError(f"{name} reports {values['metrics']} metric points for {request.baseline_ticks} ticks")
            if values["deploys"] != request.deploys_per_service:
                raise ValueError(f"{name} reports {values['deploys']} deploys, expected {request.deploys_per_service}")
        elif values["metrics"] < METRICS_PER_TICK * ticks or values["deploys"] < request.deploys_per_service:
            # A fixture adds older coarse points and its own deploys, so these are floors; the ingested
            # counts are still compared exactly with what the simulator reports.
            raise ValueError(f"{name} reports fewer points or deploys than the fixture window needs")
        counts.append(ServiceCounts(name, values["logs"], values["metrics"], values["deploys"]))
    return generation, baseline_hash, tuple(counts)


def _check_status(client: SimSetupClientProtocol, generation: int, baseline_hash: str, when: str) -> None:
    status = client.get_eval_status()
    if status.get("ready") is not True:
        raise ValueError(f"simulator is not ready {when}")
    reported = status.get("generation")
    if not _is_int(reported) or reported != generation:
        raise ValueError(f"simulator generation is {reported!r} {when}, setup reported {generation}")
    if status.get("snapshot_hash") != baseline_hash:
        raise ValueError(f"simulator state hash changed {when}")


def _persist_not_ready(
    engine: Engine, request: SetupRequest, reason: str, generation: int | None, baseline_hash: str | None
) -> None:
    """Best effort: leave a durable not-ready marker. Never raises."""
    try:
        with Session(bind=engine) as db:
            try:
                if generation is not None and baseline_hash is not None:
                    write_state(
                        db,
                        run_id=request.run_id,
                        generation=generation,
                        baseline_hash=baseline_hash,
                        reference_time=request.reference_time,
                        ready=False,
                        reason=reason[:255],
                    )
                else:
                    invalidate_readiness(db, reason)
                db.commit()
            except BaseException:
                db.rollback()
                raise
    except Exception:
        logger.exception("could not persist the not-ready marker after a failed setup")


def _invalidate_if_current(engine: Engine, request: SetupRequest, generation: int, reason: str) -> None:
    """Marks the stored state not ready only if it is still this run's. Never raises.

    Used when the advisory lock could not be released cleanly, so this can no
    longer assume it is the only writer. The condition is in the UPDATE itself,
    so it cannot overwrite a setup that has already replaced the row.
    """
    try:
        with Session(bind=engine) as db:
            db.execute(
                update(EvaluationState)
                .where(
                    EvaluationState.id == STATE_ROW_ID,
                    EvaluationState.run_id == request.run_id,
                    EvaluationState.generation == generation,
                )
                .values(ready=False, invalidated_reason=reason[:255])
            )
            db.commit()
    except Exception:
        logger.exception("could not mark the state not ready after a lock release failure")


def prepare_evaluation_run(engine: Engine, client: SimSetupClientProtocol, request: SetupRequest) -> SetupReceipt:
    """Resets the simulator and the backend's telemetry to a verified baseline.

    Returns a SetupReceipt only if every step succeeded. Raises
    EvaluationSetupError otherwise, after leaving the stored state not ready
    where that can be written (see the module docstring for the cases where it
    cannot). Owns its own sessions and the shared advisory lock.
    """
    _check_environment(engine, request)

    stage = "lock"
    generation: int | None = None
    baseline_hash: str | None = None
    body_completed = False
    try:
        with AdvisoryLock(engine):
            try:
                stage = "invalidate"
                with Session(bind=engine) as db:
                    try:
                        invalidate_readiness(db, "evaluation setup starting")
                        db.commit()
                    except BaseException:
                        db.rollback()
                        raise

                stage = "simulator_setup"
                response = client.eval_setup(
                    seed=request.seed,
                    reference_time=request.reference_time,
                    baseline_ticks=request.baseline_ticks,
                    tick_interval_seconds=request.tick_interval_seconds,
                    deploys_per_service=request.deploys_per_service,
                    freeze_clock=True,
                    **({"fixture_id": request.fixture_id} if request.fixture_id is not None else {}),
                )

                stage = "validate_receipt"
                with Session(bind=engine) as db:
                    backend_services = set(db.scalars(select(Service.name)))
                if not backend_services:
                    raise ValueError("the backend has no services seeded")
                generation, baseline_hash, counts = _validate_receipt(response, request, backend_services)

                stage = "validate_status"
                _check_status(client, generation, baseline_hash, "right after setup")

                stage = "cleanup"
                with Session(bind=engine) as db:
                    try:
                        delete_current_telemetry(db)
                        db.commit()
                    except BaseException:
                        db.rollback()
                        raise

                # One transaction from here: baseline rows and the ready flag
                # commit together, or neither does.
                with Session(bind=engine) as db:
                    try:
                        stage = "ingest_baseline"
                        ingest_services(db, client)
                        db.flush()

                        stage = "verify_counts"
                        actual = telemetry_counts(db)
                        for expected in counts:
                            seen = actual.get(expected.service, {})
                            want = {"logs": expected.logs, "metrics": expected.metrics, "deploys": expected.deploys}
                            if seen != want:
                                raise ValueError(
                                    f"{expected.service} has {seen} after ingestion, setup reported {want}"
                                )

                        stage = "verify_status"
                        _check_status(client, generation, baseline_hash, "after ingesting the baseline")

                        stage = "publish"
                        write_state(
                            db,
                            run_id=request.run_id,
                            generation=generation,
                            baseline_hash=baseline_hash,
                            reference_time=request.reference_time,
                            ready=True,
                        )
                        db.commit()
                    except BaseException:
                        db.rollback()
                        raise

                # Still under the lock: confirm from a fresh session that the
                # ready state really is what is durable, before letting go.
                stage = "confirm"
                with Session(bind=engine) as db:
                    state = get_state(db)
                    if state is None or not state.ready or state.run_id != request.run_id:
                        raise ValueError("the ready state was not durable after commit")
                    if state.generation != generation or state.baseline_hash != baseline_hash:
                        raise ValueError("the durable state does not match the receipt")
                body_completed = True
            except BaseException as exc:
                # Still inside the lock, so nothing else can change the batch
                # while the not-ready marker is written.
                _persist_not_ready(engine, request, f"setup failed at {stage}: {exc}", generation, baseline_hash)
                raise
    except EvaluationSetupError:
        raise
    except IngestionBusyError as exc:
        raise EvaluationSetupError("lock", str(exc)) from exc
    except BaseException as exc:
        if body_completed:
            # Every step succeeded and the ready state is published, but letting
            # go of the lock failed or was interrupted. The lock connection was
            # discarded, so the server drops the lock, but this call can no
            # longer vouch for the run: no receipt is returned, and the state is
            # marked not ready, only if it is still this run's, since another
            # setup may have started the moment the lock freed. This holds for
            # an interrupt too.
            _invalidate_if_current(engine, request, generation, f"lock release failed after setup: {exc!r}")
            if isinstance(exc, Exception):
                raise EvaluationSetupError("unlock", str(exc)) from exc
            raise  # an interrupt goes on unchanged
        if isinstance(exc, Exception):
            raise EvaluationSetupError(stage, str(exc)) from exc
        raise

    return SetupReceipt(
        run_id=request.run_id,
        generation=generation,
        baseline_hash=baseline_hash,
        reference_time=request.reference_time,
        seed=request.seed,
        baseline_ticks=request.baseline_ticks if request.fixture_id is None else response["baseline_ticks"],
        tick_interval_seconds=(
            request.tick_interval_seconds if request.fixture_id is None else response["tick_interval_seconds"]
        ),
        deploys_per_service=request.deploys_per_service,
        counts=counts,
        fixture_id=request.fixture_id or "",
        fixture_version=response.get("fixture_version") or "",
    )
